import logging
import re
import pandas as pd
import numpy as np
import pypsa
from pypsa.descriptors import get_switchable_as_dense as get_as_dense, expand_series, get_activity_mask
from pypsa.optimization.common import reindex
import os

from _helpers import get_investment_periods
# from add_electricity import load_costs, update_transmission_costs

import xarray as xr
import warnings
warnings.simplefilter(action='ignore', category=FutureWarning) # Comment out for debugging and development

idx = pd.IndexSlice
logger = logging.getLogger(__name__)


"""
********************************************************************************
    Operational limits
********************************************************************************
"""

def calc_max_gen_potential(n, sns, gens, incl_pu, weightings, active, cf_limit, extendable=False):
    suffix = "" if extendable == False else "-ext"
    p_max_pu = get_as_dense(n, 'Generator', "p_max_pu", sns)[gens] if incl_pu else pd.DataFrame(1, index=sns, columns=gens)
    p_max_pu.columns.name = f'Generator{suffix}'
    
    if n.multi_invest:
        cf_limit_h = pd.DataFrame(0, index=sns, columns=gens)
        for y in cf_limit_h.index.get_level_values(0).unique():
            cf_limit_h.loc[y] = cf_limit[y]
    else:
        cf_limit_h = pd.DataFrame(cf_limit[sns[0].year], index=sns, columns=gens) * weightings[gens]
    
    if not extendable:
        return (cf_limit_h[gens] * active[gens] * p_max_pu * weightings[gens] * n.generators.loc[gens, "p_nom"]).sum(axis=1)
    p_nom = n.model.variables["Generator-p_nom"].sel({f"Generator{suffix}": gens})
    potential = xr.DataArray(cf_limit_h[gens] * active[gens] * p_max_pu * weightings[gens])
    potential = potential.rename({"Generator":"Generator-ext"}) if "Generator" in potential.dims else potential
    
    return (potential * p_nom).sum(f'Generator{suffix}')

def group_and_sum(data, groupby_func):
    grouped_data = data.groupby(groupby_func).sum()
    return grouped_data.sum(axis=1) if len(grouped_data) > 1 else grouped_data
    
def apply_operational_constraints(n, sns, **kwargs):
    energy_unit_conversion = {"GW":1e3, "GJ": 1/3.6, "TJ": 1000/3.6, "PJ": 1e6/3.6, "GWh": 1e3, "TWh": 1e6}
    apply_to = kwargs["apply_to"]

    carrier = [c.strip() for c in kwargs["carrier"].split("+")]
    bus = kwargs["bus"]
    period = kwargs["period"]
    type_ = "energy_power" if kwargs["type"] in ["primary_energy", "output_energy", "output_power"] else "capacity_factor"

    if (period  == "week") & (max(n.snapshot_weightings["generators"])>1):
        logger.warning(
            "Applying weekly operational limits and time segmentation should be used with caution as the snapshot weightings might not align with the weekly grouping."
        )
    incl_pu = kwargs["incl_pu"]
    limit = kwargs["limit"]

    sense = "<=" if limit == "max" else ">="

    if len(sns) <8760 and not n.multi_invest and period in ["week", "month"]: #conditions for rolling horizon analysis monthly
        sns = sns[sns.month == sns.month[0]] # ignore overlap with next month for monthly limits

    cf_limit = 0 * kwargs["values"] if type_ == "energy_power" else kwargs["values"]
    en_pow_limit = 0 * kwargs["values"] if type_ == "capacity_factor" else kwargs["values"]

    if ((kwargs["type"] in ["primary_energy", "output_energy"]) & (kwargs["units"] != "MWh")) or ((kwargs["type"] == "output_power") & (kwargs["units"] != "MW")):
        en_pow_limit *= energy_unit_conversion[kwargs["units"]]

    years = get_investment_periods(sns, n.multi_invest)

    filtered_gens = n.generators.query("carrier in @carrier") if len(carrier)>1 else n.generators.query("carrier == @carrier")
    if bus != "global":
        filtered_gens = filtered_gens.query("bus == @bus")
    fix_i = filtered_gens.query("not p_nom_extendable").index if apply_to in ["fixed", "all"] else []
    ext_i = filtered_gens.query("p_nom_extendable").index if apply_to in ["extendable", "all"] else []
    filtered_gens = filtered_gens.loc[list(fix_i) + list(ext_i)]

    if len(filtered_gens) == 0:
        return

    efficiency = get_as_dense(n, "Generator", "efficiency", inds=filtered_gens.index) if kwargs["type"] == "primary_energy" else pd.DataFrame(1, index=n.snapshots, columns = filtered_gens.index)
    weightings = (1/efficiency).multiply(n.snapshot_weightings.generators, axis=0)

    # if only extendable generators only select snapshots where generators are active
    min_year = n.generators.loc[filtered_gens.index, "build_year"].min()
    sns_active = sns[sns.get_level_values(0) >= min_year] if n.multi_invest else sns[sns.year >= min_year]
    act_gen = (n.model.variables['Generator-p'].loc[sns_active, filtered_gens.index] * weightings.loc[sns_active]).sel(Generator=filtered_gens.index).sum('Generator')
    act_gen_pow = (n.model.variables['Generator-p'].loc[sns_active, filtered_gens.index]).sel(Generator=filtered_gens.index).sum('Generator')

    timestep = "timestep" if n.multi_invest else "snapshot"
    groupby_dict = {
        "year": f"{timestep}.year",
        "month": f"{timestep}.month",
        "week": f"{timestep}.week",
        "hour": None
    }

    active = get_activity_mask(n, "Generator", sns).astype(int)
    if type_ != "energy_power":
        max_gen_fix = calc_max_gen_potential(n, sns, fix_i, incl_pu, weightings, active, cf_limit, extendable=False) if len(fix_i)>0 else 0
        max_gen_ext = calc_max_gen_potential(n, sns, ext_i, incl_pu, weightings, active, cf_limit, extendable=True) if len(ext_i)>0 else 0

    if groupby := groupby_dict[period]:
        for y in years:
            year_sns = sns_active[sns_active.get_level_values(0)==y] if n.multi_invest else sns_active
            if len(year_sns) > 0:
                if type_ == "capacity_factor":
                    lhs = (act_gen - max_gen_ext) 
                    if isinstance(max_gen_fix, (int, float)):
                        rhs = max_gen_fix
                        skip_constraint = 0 if rhs >=0 else 1
                    else:
                        rhs = max_gen_fix.loc[y] if n.multi_invest else max_gen_fix.loc[year_sns]
                        skip_constraint = 0 if (rhs >=0).any().any() else 1
                else:
                    lhs = act_gen
                    rhs = en_pow_limit[y]
                    skip_constraint = 0 if rhs >0 else 1 
                if not skip_constraint:
                    lhs = lhs.sel(snapshot=year_sns)
                    lhs_p = lhs.sum() if period == "year" else lhs.groupby(groupby).sum()
                    rhs_p = (
                        rhs
                        if isinstance(rhs, (int, float))
                        else xr.DataArray(rhs).groupby(groupby).sum()
                    )
                    n.model.add_constraints(lhs_p, sense, rhs_p, name=f'{limit}-{kwargs["carrier"]}-{period}-{kwargs["apply_to"][:3]}-{y}')

    else:

        lhs = (act_gen - max_gen_ext).sel(snapshot = sns_active) if type_ == "capacity_factor" else act_gen_pow.sel(snapshot = sns_active)
        if kwargs["type"] == "output_energy":
            logging.warning("Energy limits are not yet implemented for hourly operational limits.")
            return

        if type_ == "capacity_factor":
            if isinstance(max_gen_fix, int):
                rhs = max_gen_fix
            else:
                rhs = xr.DataArray(max_gen_fix.loc[sns_active])
                rhs = rhs.rename({"dim_0": "snapshot"}) if rhs.dims[0] == "dim_0" else rhs # in the case of index name not being snapshot

        else:
            rhs = pd.Series(index = sns)
            if n.multi_invest:
                for y in years:
                    rhs.loc[y] = en_pow_limit[y]
            else:
                rhs.loc[str(years[0])] = en_pow_limit[years[0]]

        n.model.add_constraints(lhs, sense, rhs, name = f'{limit}-{kwargs["carrier"]}-hour-{kwargs["apply_to"][:3]}')

def set_operational_limits(n, sns, scenario_setup, snakemake, exclude_flag=[]):

    op_limits = pd.read_excel(
        os.path.join(scenario_setup["sub_path"], "operational_constraints.xlsx"),
        sheet_name='operational_constraints',
        index_col=list(range(9)),
    )

    if scenario_setup["operational_limits"] not in op_limits.index.get_level_values(0).unique():
        logging.warning(f"Operational limits for scenario {scenario_setup['operational_limits']} not found, skipping.")
        return
    op_limits = op_limits.loc[scenario_setup["operational_limits"]]

    if len(exclude_flag) > 0:
        logging.warning(f"Excluding operational limits that are specified in {exclude_flag}.")
        op_limits = op_limits.loc[~op_limits.index.get_level_values(3).str.contains("|".join(exclude_flag))]

    #drop rows where all NaN
    op_limits = op_limits.loc[~(op_limits.isna().all(axis=1))]
    for idx, row in op_limits.iterrows():
        apply_operational_constraints(
            n, sns, 
            bus = idx[0], carrier = idx[1], 
            type = idx[2], values = row, 
            period = idx[3], incl_pu = idx[4],
            limit = idx[5], apply_to = idx[6],
            units = idx[7],
        )

def ccgt_steam_constraints(n, sns, scenario_setup, snakemake):
    # At each bus HRSG power is limited by what OCGT power production at that bus
    config = snakemake.config["electricity"]["conventional_generators"]
    p_nom_ratio = config["ccgt_st_to_gt_ratio"]

    ocgt_carriers = pd.read_excel(
            os.path.join(scenario_setup["sub_path"], "aux_stg_feed.xlsx"), 
            sheet_name='allowable_carriers',
            index_col=[0,1,2],
    ).loc[scenario_setup["aux_stg_feed"]]

    years = n.investment_periods if n.multi_invest else [n.snapshots[0].year]
    
    for bus in n.buses.index:
        for y in years:

            carriers = ocgt_carriers[y]
            carriers =carriers[carriers==True]
            carriers = carriers.reset_index().set_index("carrier")

            fix_carriers = carriers[(carriers["apply_to"] == "fixed") | (carriers["apply_to"] == "all")].index
            ext_carriers = carriers[(carriers["apply_to"] == "extendable") | (carriers["apply_to"] == "all")].index
            
            fix_ocgt_gens = n.generators.query("bus == bus & carrier in @fix_carriers & p_nom_extendable == 0").index
            ext_ocgt_gens = n.generators.query("bus == bus & carrier in @ext_carriers & p_nom_extendable == 1").index
            ocgt_gens = list(fix_ocgt_gens) + list(ext_ocgt_gens)

            if len(n.investment_periods) > 0:
                sns_y = sns[sns.get_level_values(0)==y]
                ccgt_hrsg = n.generators[n.get_active_assets("Generator",y)].query("bus == bus & carrier == 'ccgt_steam'").index
            else:
                sns_y = sns
                ccgt_hrsg = n.generators.query("bus == bus & carrier == 'ccgt_steam'").index

            if len(ccgt_hrsg) == 0:
                continue
            lhs = (n.model.variables['Generator-p'].loc[sns_y, ccgt_hrsg] - p_nom_ratio*n.model.variables['Generator-p'].loc[sns_y, ocgt_gens]).sum("Generator")
            rhs = 0
            n.model.add_constraints(lhs, "<=", rhs, name = f'ccgt_steam_limit-{bus}-{y}')

"""
********************************************************************************
    Limit number of start-ups for coal plant
********************************************************************************
"""
def limit_coal_start_ups_capacity(n, sns, limit, full_outages_pu_max):

    delta_full_outages_up = full_outages_pu_max.diff().fillna(0)
    delta_full_outages_up[delta_full_outages_up<0] = 0
    delta_full_outages_up = delta_full_outages_up.groupby(level=0).sum()
    delta_full_outages_up.columns.name = "Generator-com" # reindex for Xarray

    # Limit coal plant start-ups
    coal_gens = n.generators.query("carrier == 'coal' & committable").index
    lhs = n.model.variables['Generator-start_up'].sel({"Generator-com":coal_gens}).groupby("period").sum()
    rhs = limit + delta_full_outages_up
    n.model.add_constraints(lhs, "<=", rhs, name = f'coal_startup_limits')

"""
********************************************************************************
    Reserve margin
********************************************************************************
"""
def check_active(n, c, y, list):
    active = n.df(c).index[n.get_active_assets(c, y)] if n.multi_invest else list
    return list.intersection(active)

def reserve_margin_constraints(n, sns, scenario_setup, snakemake):
    ###################################################################################
    # Reserve margin above maximum peak demand in each year
    # The sum of res_margin_carriers multiplied by their assumed constribution factors
    # must be higher than the maximum peak demand in each year by the reserve_margin value

    # AM added: allow reserve_margin = none to skip constraint entirely
    if str(scenario_setup.get("reserve_margin", "none")).strip().lower() in ["none", "0", "false", ""]:
        return

    endogenous_decom_start_year = snakemake.config["electricity"]["conventional_generators"]["endogenous_decomssioning_start_year"]
    decom_periods = n.investment_periods[n.investment_periods >= endogenous_decom_start_year]


    res_margin = pd.read_excel(
        os.path.join(scenario_setup["sub_path"], "reserve_margin.xlsx"), 
        sheet_name="reserve_margin",
        index_col=[0,1]).loc[scenario_setup["reserve_margin"]].drop("units", axis=1)

    capacity_credit = pd.read_excel(
            os.path.join(scenario_setup["sub_path"], "reserve_margin.xlsx"), 
            sheet_name="capacity_credits",
            index_col=[0])[scenario_setup["capacity_credits"]]

    res_mrgn_active = res_margin.loc["reserve_margin_active"]
    res_mrgn = res_margin.loc["reserve_margin"]

    peak = n.loads_t.p_set.loc[sns].sum(axis=1).groupby(sns.get_level_values(0)).max() if n.multi_invest else n.loads_t.p_set.loc[sns].sum(axis=1).max()
    peak = peak if n.multi_invest else pd.Series(peak, index = sns.year.unique())
    #capacity_credit = snakemake.config["electricity"]["reserves"]["capacity_credit"]

    for y in peak.index:
        if res_mrgn_active[y]:    

            fix_i = n.generators.query("not p_nom_extendable & carrier in @capacity_credit").index
            ext_i = n.generators.query("p_nom_extendable & carrier in @capacity_credit").index
    
            fix_cap = 0
            lhs = 0
            for c in ["Generator", "StorageUnit"]:
                fix_i = n.df(c).query("not p_nom_extendable & carrier in @capacity_credit.index").index
                fix_i = check_active(n, c, y, fix_i)

                fix_cap += (
                    n.df(c).loc[fix_i, "carrier"].map(capacity_credit)
                    * n.df(c).loc[fix_i, "p_nom"]
                ).sum()
            
                ext_i = n.df(c).query("p_nom_extendable & carrier in @capacity_credit.index").index
                ext_i = check_active(n, c, y, ext_i)
    
                lhs += (
                    n.model.variables[f"{c}-p_nom"].sel({f"{c}-ext":ext_i}) 
                    *xr.DataArray(n.df(c).loc[ext_i, "carrier"].map(capacity_credit)).rename({f"{c}":f"{c}-ext"})
                ).sum(f"{c}-ext")

            #### Remove decommisioned coal from the reserve margin
            coal_decom = 0
            if scenario_setup["endogenous_coal_decom"]:
                coal_gens = n.generators.query("carrier == 'coal' and not p_nom_extendable").index
                coal_gens = check_active(n, "Generator", y, coal_gens)
                for gen in coal_gens:
                    p_nom = n.generators.loc[gen, "p_nom"]
                    retired_sum= [f"{gen}_{y_it}" for y_it in decom_periods if y_it <= y]    
                    p_nom_retired = n.model.variables["Generator-p_nom_ret"].sel({"Generator-ret":retired_sum}).sum()
                    if len(retired_sum) > 0:
                        coal_decom += capacity_credit.loc["coal"] * p_nom * p_nom_retired

            if coal_decom !=0:
                lhs = lhs - coal_decom
            rhs = peak.loc[y]*(1+res_mrgn[y]) - fix_cap
            n.model.add_constraints(lhs, ">=", rhs, name = f"reserve_margin_{y}")    

def add_annual_co2_constraints(n, sns, scenario_setup, gen_emissions):

    annual_limits = pd.read_excel(
        os.path.join(scenario_setup["sub_path"], "emissions.xlsx"),
        sheet_name="annual_carbon_constraint",
        index_col=[0]).loc[scenario_setup["co2_cap"]]  # AM adjusted: was carbon_constraints, which also holds the unrelated CT_REINVEST flag

    conv = 1
    if annual_limits.unit.split("/")[0] == "Mt":
        conv = 1e9 # convert to kgCO2
    elif annual_limits.units.split("/")[0] == "Gt":
        conv = 1e12 # convert to kgCO2

    gen_p = n.model.variables['Generator-p']
    gen_p = gen_p.sel(Generator = gen_emissions.index)

    for y in n.investment_periods:
        lhs = gen_p.sel(period=y).sum("timestep") * gen_emissions[str(y)]
        rhs = (annual_limits.loc[y] * conv)
        n.model.add_constraints(lhs, "<=", rhs, name = f'annual_carbon_limits_{y}')


# AM added -----------------------------------------------------------------------
def add_ct_reinvestment_constraint(n, sns, SCENARIO_SETUP, snakemake):
    """
    Two-stage CT revenue recycling constraint (Paper 0).

    Reads 2030 emissions from the solved reference scenario (e.g. P0_BASE for
    P0_BASE_R), calculates CT revenues at the official SA 2030 headline rate
    (462 R/tCO2), and enforces a minimum annualised RE investment >=
    base RE investment + reinvest_fraction * those revenues.

    reinvest_fraction is read from SCENARIO_SETUP["reinvest_fraction"] (xlsx
    column in scenarios_to_run.xlsx); defaults to 1.0 (full reinvestment,
    e.g. P0_CT_R) if the column is missing or blank for this scenario. Set
    to 0.5 for a 50/50 scenario (e.g. P0_CT_R50), where the remaining half
    of CT revenue is assumed returned to households as a lump-sum transfer
    in the household microsimulation, not inside PyPSA.

    Must be called after scale_costs(n, 1e3) — capital_cost in n is already
    divided by 1e3, so ct_revenues is scaled by the same factor.
    """
    # AM added 2026-12-07: scenarios with reinvest_rule = lumpsum use the investment-sum rule below;
    # every other scenario keeps the annualised rule of this function unchanged.
    if str(SCENARIO_SETUP.get("reinvest_rule", "none")).strip().lower() == "lumpsum":
        return add_ct_reinvestment_constraint_lumpsum(n, sns, SCENARIO_SETUP, snakemake)
    reinvest_carriers = ['wind', 'wind_low', 'solar_pv', 'solar_pv_low']
    ct_rate = 462  # R/tCO2 — official SA 2030 headline rate

    # Step 1: paths to reference scenario outputs (strip trailing "_R" or
    # "_R<digits>" suffix, e.g. "_R" or "_R50", not just any "_R" substring —
    # SCENARIO_SETUP is a pandas Series, so the scenario name is .name, not a key)
    base_scenario  = re.sub(r"_R\d*$", "", SCENARIO_SETUP.name)
    reinvest_fraction = SCENARIO_SETUP.get("reinvest_fraction", 1.0)
    if pd.isna(reinvest_fraction):
        reinvest_fraction = 1.0
    working_folder = snakemake.config["scenarios"]["working_folder"]
    options        = snakemake.wildcards.options
    base_net_path  = os.path.join(
        "results", working_folder, base_scenario, options, "networks", "solved.nc"
    )
    base_emis_path = os.path.join(
        "results", working_folder, base_scenario, options, "outputs", "generator_emissions.csv"
    )

    # Step 2: load reference network and emission factors (pypsa imported at module level)
    n_base = pypsa.Network(base_net_path)
    # gen_emissions: index=period (2025,2030), columns=generator names, values=kgCO2/MWh
    gen_emissions = pd.read_csv(base_emis_path, index_col=0)

    # Step 3: annual generation per generator in 2030 from reference
    # generators_t.p has MultiIndex (period, snapshot) in multi-invest mode
    # AM adjusted: must weight by snapshot_weightings before summing — raw .sum() gives MW not MWh
    #gen_p_annual = n_base.generators_t.p.groupby(level=0).sum()  # AM adjusted: wrong — no weighting
    w            = n_base.snapshot_weightings["generators"]        # MWh weighting per snapshot
    gen_p_annual = n_base.generators_t.p.mul(w, axis=0).groupby(level=0).sum()  # period × generator [MWh]
    gen_p_2030   = gen_p_annual.loc[2030]                         # Series: generator → MWh

    # align generators present in both generation and emission-factor data
    common_gens  = gen_emissions.columns.intersection(gen_p_2030.index)
    ef_2030      = gen_emissions.loc[2030, common_gens]           # kgCO2/MWh

    emissions_kg = (gen_p_2030[common_gens] * ef_2030).sum()      # kgCO2
    emissions_t  = emissions_kg / 1000                             # tCO2

    ct_revenues  = ct_rate * emissions_t * reinvest_fraction        # R

    logger.info(
        f"CT reinvestment [{SCENARIO_SETUP.name}]: "
        f"{emissions_t/1e6:.2f} MtCO2 × {ct_rate} R/t × {reinvest_fraction:.0%} "
        f"= {ct_revenues/1e9:.2f} bn ZAR reinvested"
    )

    # Step 3.5: baseline RE investment from reference scenario (already in scaled kZAR/MW,
    # because capital_cost is stored post-scale_costs in the solved .nc)
    base_re_gens = n_base.generators.query(
        "carrier in @reinvest_carriers and build_year == 2030 and p_nom_extendable"
    )
    base_re_investment = (base_re_gens.p_nom_opt * base_re_gens.capital_cost).sum()  # kZAR/yr

    logger.info(
        f"CT reinvestment [{SCENARIO_SETUP.name}]: "
        f"base RE investment = {base_re_investment/1e6:.2f} bn kZAR/yr, "
        f"CT revenues = {ct_revenues/1e9:.2f} bn ZAR → "
        f"total RHS = {(base_re_investment + ct_revenues/1e3)/1e6:.2f} bn kZAR/yr"
    )

    # Step 4: extendable RE generators in the _R scenario
    add_gens = n.generators.query(
        "carrier in @reinvest_carriers and build_year == 2030 and p_nom_extendable"
    )

    if add_gens.empty:
        logger.warning(
            "add_ct_reinvestment_constraint: no extendable RE generators "
            "with build_year=2030 found — constraint skipped."
        )
        return

    # Step 5: linopy constraint
    # RHS = baseline RE investment (from reference) + CT revenues — both in scaled kZAR
    # capital_cost already divided by 1e3 via scale_costs; ct_revenues scaled equally
    p_nom = n.model.variables["Generator-p_nom"].sel({"Generator-ext": add_gens.index})
    costs = xr.DataArray(
        add_gens["capital_cost"].values,
        dims=["Generator-ext"],
        coords={"Generator-ext": add_gens.index.values}
    )
    lhs = (p_nom * costs).sum("Generator-ext")

    # on top of baseline: total RE investment >= base_investment + CT_revenues
    rhs = base_re_investment + ct_revenues / 1e3

    n.model.add_constraints(lhs >= rhs, name="ct_reinvestment")

    logger.info(
        f"CT reinvestment constraint added: "
        f"annualised RE investment >= base {base_re_investment/1e6:.2f} + "
        f"CT {ct_revenues/1e9:.2f} bn ZAR "
        f"({len(add_gens)} extendable RE generators)"
    )


def add_ct_reinvestment_constraint_multiyear(n, sns, SCENARIO_SETUP, snakemake):
    """
    Multi-period CT revenue recycling constraint (Paper 1).

    For each investment period y, reads base scenario emissions in period y,
    looks up the CT_2050 rate for year y, and enforces:
        annualized RE investment (build_year==y) >= base_RE_investment[y] + CT_revenues[y]

    Constraint is skipped for periods where CT_2050 rate == 0.
    Must be called after scale_costs(n, 1e3).
    """
    # AM added 2026-12-07: scenarios with reinvest_rule = lumpsum use the investment-sum rule below;
    # every other scenario keeps the annualised rule of this function unchanged.
    if str(SCENARIO_SETUP.get("reinvest_rule", "none")).strip().lower() == "lumpsum":
        return add_ct_reinvestment_constraint_lumpsum(n, sns, SCENARIO_SETUP, snakemake)
    reinvest_carriers = ['wind', 'wind_low', 'solar_pv', 'solar_pv_low']
    # Storage carriers included in the reinvestment pool (alongside RE generators).
    # PHS excluded: resource-constrained, decades-long lead times, not a realistic
    # near-term CT reinvestment target in SA.
    reinvest_storage_carriers = ['battery_1h', 'battery_4h', 'battery_8h']

    # Load CT_2050 rate trajectory from emissions.xlsx
    working_folder = snakemake.config["scenarios"]["working_folder"]
    emis_xlsx = os.path.join("scenarios", working_folder, "sub_scenarios", "emissions.xlsx")
    ct_raw = pd.read_excel(emis_xlsx, sheet_name="carbon_tax", index_col=0)
    ct_row = ct_raw.loc["CT_2050"].drop("units").dropna()
    ct_row.index = ct_row.index.astype(int)  # year → R/tCO2

    # Base scenario paths
    base_scenario  = SCENARIO_SETUP.name.replace("_R", "")
    options        = snakemake.wildcards.options
    base_net_path  = os.path.join("results", working_folder, base_scenario, options, "networks", "solved.nc")
    base_emis_path = os.path.join("results", working_folder, base_scenario, options, "outputs", "generator_emissions.csv")

    n_base = pypsa.Network(base_net_path)
    gen_emissions = pd.read_csv(base_emis_path, index_col=0)
    gen_emissions.index = gen_emissions.index.astype(int)

    # Weighted annual generation per generator per period [MWh]
    w = n_base.snapshot_weightings["generators"]
    gen_p_annual = n_base.generators_t.p.mul(w, axis=0).groupby(level=0).sum()

    for y in n.investment_periods:
        ct_rate = ct_row.get(y, 0)
        if ct_rate == 0:
            logger.info(f"CT reinvestment multiyear [{SCENARIO_SETUP.name}]: period {y} — rate=0, skipping")
            continue

        if y not in gen_p_annual.index:
            logger.warning(f"CT reinvestment multiyear [{SCENARIO_SETUP.name}]: period {y} not in base generation, skipping")
            continue

        # snapshot_weightings["generators"] sums to ~8760h per period (verified: one
        # representative year). gen_p_annual.loc[y] is therefore already annual MWh.
        # Both LHS (p_nom * capital_cost, annualised kZAR/yr) and RHS (annual CT
        # revenues) are on the same annual basis — no years_in_period division needed.
        # 50% of annual CT revenues are reinvested in RE + storage; the other 50%
        # represents other government spending (social transfers, budget etc.).
        REINVEST_FRACTION = 0.5
        gen_p_y     = gen_p_annual.loc[y]                      # MWh/yr (annual)
        common      = gen_emissions.columns.intersection(gen_p_y.index)
        ef_y        = gen_emissions.loc[y, common] if y in gen_emissions.index else gen_emissions.iloc[-1][common]
        emissions_t = (gen_p_y[common] * ef_y).sum() / 1000   # tCO2/yr
        ct_revenues = ct_rate * emissions_t * REINVEST_FRACTION  # R/yr (50% reinvested)

        # Base scenario: annualised RE + storage investment built in period y
        base_re = n_base.generators.query(
            "carrier in @reinvest_carriers and build_year == @y and p_nom_extendable"
        )
        base_su = n_base.storage_units.query(
            "carrier in @reinvest_storage_carriers and build_year == @y and p_nom_extendable"
        )
        base_re_investment = (
            (base_re.p_nom_opt * base_re.capital_cost).sum()
            + (base_su.p_nom_opt * base_su.capital_cost).sum()
        )  # kZAR/yr

        logger.info(
            f"CT reinvestment multiyear [{SCENARIO_SETUP.name}] {y}: "
            f"{emissions_t/1e6:.2f} MtCO2/yr × {ct_rate} R/t × {REINVEST_FRACTION:.0%} "
            f"= {ct_revenues/1e9:.2f} bn ZAR/yr reinvested in RE+storage"
        )

        # _R scenario: extendable RE generators built in period y
        add_gens = n.generators.query(
            "carrier in @reinvest_carriers and build_year == @y and p_nom_extendable"
        )
        # _R scenario: extendable storage built in period y
        add_sus = n.storage_units.query(
            "carrier in @reinvest_storage_carriers and build_year == @y and p_nom_extendable"
        )
        if add_gens.empty and add_sus.empty:
            logger.warning(
                f"CT reinvestment multiyear [{SCENARIO_SETUP.name}] {y}: "
                "no extendable RE generators or storage found — skipping this period."
            )
            continue

        # LHS: sum of (p_nom × capital_cost) for RE generators + storage units
        lhs_parts = []
        if not add_gens.empty:
            p_nom = n.model.variables["Generator-p_nom"].sel({"Generator-ext": add_gens.index})
            costs = xr.DataArray(
                add_gens["capital_cost"].values,
                dims=["Generator-ext"],
                coords={"Generator-ext": add_gens.index.values}
            )
            lhs_parts.append((p_nom * costs).sum("Generator-ext"))
        if not add_sus.empty:
            s_nom = n.model.variables["StorageUnit-p_nom"].sel({"StorageUnit-ext": add_sus.index})
            su_costs = xr.DataArray(
                add_sus["capital_cost"].values,
                dims=["StorageUnit-ext"],
                coords={"StorageUnit-ext": add_sus.index.values}
            )
            lhs_parts.append((s_nom * su_costs).sum("StorageUnit-ext"))
        lhs = sum(lhs_parts)

        rhs = base_re_investment + ct_revenues / 1e3  # both in kZAR

        n.model.add_constraints(lhs >= rhs, name=f"ct_reinvestment_{y}")

        logger.info(
            f"CT reinvestment_{y} added: RE+storage invest >= {base_re_investment/1e6:.2f} "
            f"+ {ct_revenues/1e9:.2f} bn ZAR "
            f"({len(add_gens)} generators, {len(add_sus)} storage units)"
        )
# AM added -----------------------------------------------------------------------


# AM added 2026-12-07 ------------------------------------------------------------
def add_ct_reinvestment_constraint_lumpsum(n, sns, SCENARIO_SETUP, snakemake):
    """
    CT revenue recycling as an investment sum ("lump sum"), on top of a solved reference run.

    For every period y with a carbon tax (up to reinvest_until):

        sum(p_nom x investment per MW) of new wind and PV built in y
            >=  the same sum in the reference run  +  reinvest_fraction x years x rate(y) x E_ref(y)

    investment per MW = overnight capex x total_vs_overnight_capex_ratio (construction interest),
    without annuity and without FOM. E_ref(y) = emissions of the reference run in period y.
    The right-hand side is a fixed number taken from a solved run, so the constraint does not
    put a price on the emissions of the run it is added to.

    years: 1 for the first period with a tax (the tax starts in that year), otherwise the length
    of the block the period stands for (5 for 2035, 2040, ...). rate(y) is read from the row
    reinvest_tax_path of emissions.xlsx (sheet carbon_tax); for the blocks after the first one
    that row holds the block mean of the yearly rates.

    Runs over several periods are built as a chain: the run with reinvest_until = 2035 takes the
    run with reinvest_until = 2030 as reference, and so on. Floors of earlier periods are carried
    over unchanged from the reference (outputs/reinvest_floors.csv); only the periods that the
    reference does not have yet are computed from the reference's emissions and new build.

    Columns in the scenario file (all optional except reinvest_rule):
        reinvest_rule        lumpsum
        reinvest_reference   reference run (default: scenario name without trailing _R / _R<digits>)
        reinvest_tax_path    row of the carbon_tax sheet (default: the run's own carbon_tax)
        reinvest_until       last period with a floor (default: last period of the run)
        reinvest_fraction    share of the tax that is reinvested (default 1.0)

    Must be called after scale_costs(n, 1e3): everything here is in kZAR.
    """
    from add_electricity import load_extendable_parameters

    reinvest_carriers = ['wind', 'wind_low', 'solar_pv', 'solar_pv_low']
    name = SCENARIO_SETUP.name

    def opt(key, default):
        v = SCENARIO_SETUP.get(key, default)
        if v is None or (isinstance(v, float) and pd.isna(v)) or str(v).strip().lower() in ("none", "", "nan"):
            return default
        return v

    periods = [int(y) for y in n.investment_periods]
    reference = str(opt("reinvest_reference", re.sub(r"_R\d*$", "", name)))
    fraction = float(opt("reinvest_fraction", 1.0))
    tax_path = str(opt("reinvest_tax_path", opt("carbon_tax", "")))
    until = int(float(opt("reinvest_until", periods[-1])))
    if tax_path == "":
        raise ValueError(f"{name}: reinvest_rule = lumpsum needs reinvest_tax_path (or a carbon_tax)")
    if reference == name:
        raise ValueError(f"{name}: no reference run (set reinvest_reference)")

    working_folder = snakemake.config["scenarios"]["working_folder"]
    options = snakemake.wildcards.options
    ref_dir = os.path.join("results", working_folder, reference, options)
    out_dir = os.path.join("results", working_folder, name, options, "outputs")

    # tax rates [R/tCO2] of the periods
    ct = pd.read_excel(
        os.path.join(SCENARIO_SETUP["sub_path"], "emissions.xlsx"), sheet_name="carbon_tax", index_col=0
    ).loc[tax_path]
    units = str(ct.pop("units"))
    if not units.startswith("R/t"):
        raise ValueError(f"{name}: carbon tax row {tax_path} has units {units}, expected R/t")
    ct = ct.dropna()
    ct.index = ct.index.astype(int)
    rate = {y: float(ct.get(y, 0.0)) for y in periods}
    taxed = [y for y in periods if rate[y] > 0]
    targets = [y for y in taxed if y <= until]
    if not targets:
        logger.warning(f"CT reinvestment lump sum [{name}]: no period with a tax up to {until}, nothing added")
        return
    years = {y: 1 if y == taxed[0] else y - periods[periods.index(y) - 1] for y in taxed}

    # investment per MW [kZAR/MW] by carrier and build year
    param = load_extendable_parameters(n, SCENARIO_SETUP, snakemake)

    def invest_per_mw(carrier, y):
        return float(param.loc[("overnight_capex", carrier), y]) * \
            float(param.loc[("total_vs_overnight_capex_ratio", carrier), y]) / 1e3

    def invest_sum(gens, col):
        return sum(gens.loc[g, col] * invest_per_mw(gens.loc[g, "carrier"], int(gens.loc[g, "build_year"]))
                   for g in gens.index)

    # floors already fixed in the reference (earlier stages of a chain)
    ref_floor_file = os.path.join(ref_dir, "outputs", "reinvest_floors.csv")
    carried = pd.read_csv(ref_floor_file, index_col=0) if os.path.exists(ref_floor_file) else pd.DataFrame()
    new_periods = [y for y in targets if y not in carried.index]

    if new_periods:
        n_ref = pypsa.Network(os.path.join(ref_dir, "networks", "solved.nc"))
        gen_emissions = pd.read_csv(os.path.join(ref_dir, "outputs", "generator_emissions.csv"), index_col=0)
        gen_emissions.index = gen_emissions.index.astype(int)                 # kgCO2/MWh by period
        stand_by = pd.read_csv(os.path.join(ref_dir, "outputs", "generator_stand_by_emissions.csv"),
                               index_col=[0, 1])
        if stand_by.abs().sum().sum() > 0:
            raise ValueError(f"{name}: stand-by emissions of {reference} are not zero; they are not "
                             "counted here and would have to be added")
        w = n_ref.snapshot_weightings["generators"]
        gen_p = n_ref.generators_t.p.mul(w, axis=0).groupby(level=0).sum()   # MWh by period and generator

    rows = []
    for y in targets:
        if y in carried.index:
            row = carried.loc[y].to_dict()
            row["carried_from"] = reference
        else:
            common = gen_emissions.columns.intersection(gen_p.columns)
            emissions_t = float((gen_p.loc[y, common] * gen_emissions.loc[y, common]).sum()) / 1e3
            revenue = fraction * years[y] * rate[y] * emissions_t                         # R
            ref_gens = n_ref.generators.query(
                "carrier in @reinvest_carriers and build_year == @y and p_nom_extendable")
            base_invest = invest_sum(ref_gens, "p_nom_opt")                                # kZAR
            row = dict(reference=reference, emissions_Mt=emissions_t / 1e6, rate_R_t=rate[y],
                       years=years[y], fraction=fraction, revenue_bn=revenue / 1e9,
                       reference_invest_bn=base_invest / 1e6,
                       floor_bn=base_invest / 1e6 + revenue / 1e9, carried_from="")
        rows.append(pd.Series(row, name=y))

        add_gens = n.generators.query("carrier in @reinvest_carriers and build_year == @y and p_nom_extendable")
        if add_gens.empty:
            raise ValueError(f"{name}: no extendable wind or PV with build year {y}")
        cost = xr.DataArray(
            [invest_per_mw(c, y) for c in add_gens.carrier], dims=["Generator-ext"],
            coords={"Generator-ext": add_gens.index.values})
        # check: the annualised cost in the network must follow from the same investment sum
        check = pd.Series({g: float(param.loc[("capital_cost", add_gens.loc[g, "carrier"]), y]) / 1e3
                           for g in add_gens.index})
        if not np.allclose(check.values, add_gens.capital_cost.values, rtol=1e-6):
            logger.warning(f"CT reinvestment lump sum [{name}] {y}: capital_cost in the network differs "
                           "from the parameter table; investment per MW is taken from the table")
        p_nom = n.model.variables["Generator-p_nom"].sel({"Generator-ext": add_gens.index})
        lhs = (p_nom * cost).sum("Generator-ext")
        rhs = float(row["floor_bn"]) * 1e6                                                 # kZAR
        n.model.add_constraints(lhs >= rhs, name=f"ct_reinvestment_lumpsum_{y}")
        logger.info(
            f"CT reinvestment lump sum [{name}] {y}: wind+PV investment >= {row['floor_bn']:.2f} bn ZAR "
            f"(reference {row['reference']}: {row['reference_invest_bn']:.2f} bn built + "
            f"{row['fraction']:.0%} x {row['years']} yr x {row['rate_R_t']:.1f} R/t x "
            f"{row['emissions_Mt']:.2f} Mt = {row['revenue_bn']:.2f} bn)"
            + (f", carried over from {reference}" if row["carried_from"] else ""))

    floors = pd.DataFrame(rows)
    floors.index.name = "period"
    os.makedirs(out_dir, exist_ok=True)
    floors.to_csv(os.path.join(out_dir, "reinvest_floors.csv"))
# AM added end -------------------------------------------------------------------
