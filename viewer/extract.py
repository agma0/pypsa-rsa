"""Read one solved run and write the small files the viewer shows (cache/<run>/).

    python extract.py <run>            one run
    python extract.py --regions        region outlines for the map (cache/regions.json)

Definitions follow the paper scripts (make_p0_n1_sensitivity.py, p0_cost_accounting.py,
make_p0_grid_maps.py); see README.md.
"""
import json
import os
import sys
import time
import warnings

import numpy as np
import pandas as pd

import common as C

warnings.filterwarnings('ignore')
SCALE = 1e3                  # network costs are in kZAR
MIN_EXPANSION_MW = 1.0       # as make_p0_grid_maps.py: smaller expansion is solver noise


def nested(series):
    """Series with index (bus, group) -> {bus: {group: value}}, zeros dropped."""
    out = {}
    for (bus, grp), v in series.items():
        if abs(v) > 1e-6:
            out.setdefault(bus, {})[grp] = round(float(v), 4)
    return out


def corridors(n, year):
    """Capacity per pair of regions [MW]: existing and planned lines of the year, and expansion
    chosen by the model (links named <link>-exp-<year>); larger of the two directions."""
    l = n.links
    if l.empty:
        return []
    sns = n.snapshots[n.snapshots.get_level_values(0) == year]
    is_exp = l.index.str.contains('-exp-')
    share = n.get_switchable_as_dense('Link', 'p_max_pu', sns).max().reindex(l.index)
    key = pd.MultiIndex.from_tuples([tuple(sorted((a, b))) for a, b in zip(l.bus0, l.bus1)])
    ex = pd.Series((l.p_nom_opt * share).values, index=key)[~is_exp].groupby(level=[0, 1]).max()
    built = is_exp & (l.build_year <= year).values
    xp = pd.Series(l.p_nom_opt.values, index=key)[built].groupby(level=[0, 1]).max()
    xp = xp.reindex(ex.index, fill_value=0.0)
    xp[xp < MIN_EXPANSION_MW] = 0.0
    return [{'a': a, 'b': b, 'existing': round(float(ex[a, b]), 1), 'expansion': round(float(xp[a, b]), 1)}
            for a, b in ex.index]


def grid_use(n, year, sns, w):
    """Use of each corridor in the year: hours in which the flow is at the limit in one of the two
    directions (flow >= 99.9 % of the capacity of that hour), mean use of the busier direction,
    energy per direction. Capacity and flow: all links of a direction, expansion included.
    Also returns the hourly values [corridor, (flow a->b, flow b->a, limit a->b, limit b->a), hour]
    in MW, flow measured at the sending end; corridors in the order of the list."""
    l = n.links
    if l.empty:
        return [], None
    active = (l.build_year <= year) & (l.build_year + l.lifetime > year)
    cap = n.get_switchable_as_dense('Link', 'p_max_pu', sns) * (l.p_nom_opt * active)
    by_dir = lambda frame: frame.T.groupby([l.bus0, l.bus1]).sum().T
    cap, flow = by_dir(cap), by_dir(n.links_t.p0.loc[sns])
    zero = pd.Series(0.0, index=sns)
    out, hourly = [], []
    for a, b in sorted({tuple(sorted(k)) for k in cap.columns}):
        f_ab, c_ab = flow.get((a, b), zero), cap.get((a, b), zero)
        f_ba, c_ba = flow.get((b, a), zero), cap.get((b, a), zero)
        at_limit = ((f_ab >= 0.999 * c_ab) & (c_ab > 1)) | ((f_ba >= 0.999 * c_ba) & (c_ba > 1))
        use = np.maximum((f_ab / c_ab.where(c_ab > 1)).fillna(0), (f_ba / c_ba.where(c_ba > 1)).fillna(0))
        out.append({'a': a, 'b': b, 'hours_at_limit': round(float(w[at_limit].sum()), 1),
                    'mean_use': round(float((use * w).sum() / w.sum()), 4),
                    'twh_ab': round(float((f_ab * w).sum() / 1e6), 4), 'twh_ba': round(float((f_ba * w).sum() / 1e6), 4),
                    'capacity': round(float(max(c_ab.max(), c_ba.max())), 1)})
        hourly.append([f_ab.values, f_ba.values, c_ab.values, c_ba.values])
    return out, np.array(hourly, dtype=np.float32)


def extract(run):
    import pypsa
    sys.path.insert(0, C.WORK)
    from p0_cost_accounting import retired_share, retired_coal_fom_bn

    t0 = time.time()
    n = pypsa.Network(C.solved_path(run))
    g, su, l = n.generators, n.storage_units, n.links
    out_dir = f'{C.RESULTS}/{run}/{C.OPTION}/outputs'
    buses = list(n.buses.index)
    years = [int(p) for p in n.investment_periods]
    g_grp, su_grp = g.carrier.map(C.group_of), su.carrier.map(C.group_of)
    shed = g.carrier == 'load_shedding'

    em = pd.read_csv(f'{out_dir}/generator_emissions.csv', index_col=0)          # kg/MWh by period
    has_decom = os.path.exists(f'{out_dir}/decom_status.csv')
    stats = n.statistics(groupby=False)
    defs, tax = C.definitions(), C.tax_paths()
    tax_row = defs.loc[run, 'carbon_tax'] if run in defs.index else None

    coal = g.index[(g.carrier == 'coal') & ~g.p_nom_extendable]                  # existing Eskom coal
    vre = g.index[g.carrier.str.contains('wind|solar_pv')]
    pmax = n.get_switchable_as_dense('Generator', 'p_max_pu')
    pmin = n.get_switchable_as_dense('Generator', 'p_min_pu')
    has_status = len(coal) > 0 and set(coal) <= set(n.generators_t.status.columns)

    order = list(C.GROUPS)
    gen_groups = sorted(set(g_grp), key=lambda x: (order.index(x) if x in order else 99, x))
    sto_groups = sorted(set(su_grp), key=lambda x: (order.index(x) if x in order else 99, x))
    series = (gen_groups + sto_groups + [f'charge:{s}' for s in sto_groups] + [f'level:{s}' for s in sto_groups]
              + ['demand', 'curtailment', 'net_import', 'coal_available', 'coal_online_max', 'coal_online_min'])
    pos = {s: i for i, s in enumerate(series)}
    os.makedirs(C.cache_dir(run), exist_ok=True)

    def by_bus_group(frame, bus, grp):
        """Hourly frame (columns = components) -> {(bus, group): hourly array}."""
        cols = pd.MultiIndex.from_arrays([bus.reindex(frame.columns), grp.reindex(frame.columns)])
        summed = frame.set_axis(cols, axis=1).T.groupby(level=[0, 1]).sum().T
        return {k: summed[k].values for k in summed.columns}

    per_year = {}
    for y in years:
        sns = n.snapshots[n.snapshots.get_level_values(0) == y]
        w = n.snapshot_weightings.loc[sns, 'generators']
        p = n.generators_t.p.loc[sns]
        dis = n.storage_units_t.p_dispatch.loc[sns] if len(su) else pd.DataFrame(index=sns)
        cha = n.storage_units_t.p_store.loc[sns] if len(su) else pd.DataFrame(index=sns)
        soc = n.storage_units_t.state_of_charge.loc[sns] if len(su) else pd.DataFrame(index=sns)
        load = n.loads_t.p_set.loc[sns]

        # ---- capacity in service in year y
        share = retired_share(run, y) if has_decom else pd.Series(dtype=float)
        share = share[share.index.isin(g.index)]
        g_active = (g.build_year <= y) & (g.build_year + g.lifetime > y) & ~shed
        g_cap = g.p_nom_opt * g_active
        g_cap[share.index] = g_cap[share.index] * (1 - share)               # coal retired by the model or schedule
        su_active = (su.build_year <= y) & (su.build_year + su.lifetime > y)
        su_cap = su.p_nom_opt * su_active
        cap = pd.concat([g_cap.groupby([g.bus, g_grp]).sum(), su_cap.groupby([su.bus, su_grp]).sum()])
        built = pd.concat([g_cap[g.p_nom_extendable].groupby([g.bus, g_grp]).sum(),
                           su_cap[su.p_nom_extendable].groupby([su.bus, su_grp]).sum()])
        # number of plant entries with at least 1 MW in service: input plant, and built by the model
        g_in, su_in = g_cap >= 1.0, su_cap >= 1.0
        ge, se = g.p_nom_extendable, su.p_nom_extendable
        count = pd.concat([g_in[~ge].groupby([g.bus[~ge], g_grp[~ge]]).sum(), su_in[~se].groupby([su.bus[~se], su_grp[~se]]).sum()])
        count_built = pd.concat([g_in[ge].groupby([g.bus[ge], g_grp[ge]]).sum(), su_in[se].groupby([su.bus[se], su_grp[se]]).sum()])
        gn, sn = g.p_nom_extendable & (g.build_year == y) & ~shed, su.p_nom_extendable & (su.build_year == y)
        new = pd.concat([g.p_nom_opt[gn].groupby([g.bus[gn], g_grp[gn]]).sum(),
                         su.p_nom_opt[sn].groupby([su.bus[sn], su_grp[sn]]).sum()])

        # ---- existing coal fleet: in service and retired (schedule + model), stations within their lifetime
        act = g_active[coal].astype(float)
        sh = share.reindex(coal).fillna(0.0)
        coal_fleet = {b: {'in_service': 0.0, 'retired': 0.0} for b in buses}
        for st in coal:
            coal_fleet[g.bus[st]]['in_service'] += float(g.p_nom[st] * act[st] * (1 - sh[st]))
            coal_fleet[g.bus[st]]['retired'] += float(g.p_nom[st] * act[st] * sh[st])

        # ---- energy, demand, emissions, curtailment
        e = p.mul(w, axis=0).sum()
        energy = e.groupby([g.bus, g_grp]).sum() / 1e6
        discharge = dis.mul(w, axis=0).sum().groupby([su.bus, su_grp]).sum() / 1e6
        charge = cha.mul(w, axis=0).sum().groupby([su.bus, su_grp]).sum() / 1e6
        demand = (load.mul(w, axis=0).sum().groupby(n.loads.bus).sum() / 1e6).reindex(buses, fill_value=0.0)
        common = em.columns.intersection(e.index)
        emis_g = e[common] * em.loc[y, common] / 1e9                          # Mt
        emis = emis_g.groupby(g.bus[common]).sum().reindex(buses, fill_value=0.0)
        v_active = (g.loc[vre, 'build_year'] <= y) & (g.loc[vre, 'build_year'] + g.loc[vre, 'lifetime'] > y)
        curt_h = (pmax.loc[sns, vre] * (g.loc[vre, 'p_nom_opt'] * v_active) - p[vre]).clip(lower=0)
        curt = (curt_h.mul(w, axis=0).sum().groupby(g.bus[vre]).sum() / 1e6).reindex(buses, fill_value=0.0)

        # ---- system cost (national), as make_p0_n1_sensitivity.py
        capex = float(stats[('Capital Expenditure', y)].fillna(0).sum() * SCALE / 1e9)
        opex = float(stats[('Operational Expenditure', y)].fillna(0).sum() * SCALE / 1e9)
        fom_ret = retired_coal_fom_bn(n, run, y) if has_decom else 0.0
        rate = C.tax_rate(tax, tax_row, y) if run in defs.index else None
        tax_bn = float(emis.sum()) * rate / 1e3 if rate is not None else None
        cost = {'capex_statistics_bn': capex, 'opex_statistics_bn': opex, 'fom_retired_coal_bn': fom_ret,
                'carbon_tax_rate': rate, 'carbon_tax_bn': tax_bn,
                'capital_fixed_bn': capex - fom_ret,
                'operating_excl_tax_bn': opex - (tax_bn or 0.0),
                'system_cost_excl_tax_bn': capex + opex - fom_ret - (tax_bn or 0.0),
                'tax_known': rate is not None}

        # ---- hourly series [bus, series, hour] in MW
        H = np.zeros((len(buses), len(series), len(sns)), dtype=np.float32)
        bi = {b: i for i, b in enumerate(buses)}
        for (b, grp), v in by_bus_group(p, g.bus, g_grp).items():
            H[bi[b], pos[grp]] += v
        if len(su):
            for (b, grp), v in by_bus_group(dis, su.bus, su_grp).items():
                H[bi[b], pos[grp]] += v
            for (b, grp), v in by_bus_group(cha, su.bus, su_grp).items():
                H[bi[b], pos[f'charge:{grp}']] += v
            for (b, grp), v in by_bus_group(soc, su.bus, su_grp).items():        # MWh
                H[bi[b], pos[f'level:{grp}']] += v
        for name, b in n.loads.bus.items():
            H[bi[b], pos['demand']] += load[name].values
        for b, v in curt_h.T.groupby(g.bus[vre]).sum().T.items():
            H[bi[b], pos['curtailment']] += v.values
        if len(l):
            p0, p1 = n.links_t.p0.loc[sns], n.links_t.p1.loc[sns]
            for b in buses:
                H[bi[b], pos['net_import']] = (-p0.loc[:, (l.bus0 == b).values].sum(axis=1)
                                               - p1.loc[:, (l.bus1 == b).values].sum(axis=1)).values
        if len(coal):
            in_service = g_active[coal].astype(float)
            in_service[share.index.intersection(coal)] *= (1 - share[share.index.intersection(coal)])
            avail = pmax.loc[sns, coal] * (g.loc[coal, 'p_nom'] * in_service)
            lines = {'coal_available': avail}
            if has_status:
                online = n.generators_t.status.loc[sns, coal] * g.loc[coal, 'p_nom']
                lines['coal_online_max'] = online * pmax.loc[sns, coal]
                lines['coal_online_min'] = online * pmin.loc[sns, coal]
            for name, frame in lines.items():
                for b, v in frame.T.groupby(g.bus[coal]).sum().T.items():
                    H[bi[b], pos[name]] += v.values
        stamps = sns.get_level_values(1).strftime('%Y-%m-%d %H:%M').values.astype('U16')
        np.savez_compressed(os.path.join(C.cache_dir(run), f'hourly_{y}.npz'), data=H, time=stamps)
        use, flows = grid_use(n, y, sns, w)
        if flows is not None:
            np.savez_compressed(os.path.join(C.cache_dir(run), f'flows_{y}.npz'), data=flows, time=stamps)

        per_year[str(y)] = {
            'cap': nested(cap), 'built': nested(built), 'new': nested(new),
            'count': nested(count.astype(float)), 'count_built': nested(count_built.astype(float)),
            'energy': nested(energy), 'discharge': nested(discharge), 'charge': nested(charge),
            'demand': {b: round(float(v), 4) for b, v in demand.items()},
            'emissions': {b: round(float(v), 4) for b, v in emis.items()},
            'curtailment': {b: round(float(v), 4) for b, v in curt.items()},
            'corridors': corridors(n, y), 'grid_use': use, 'coal_fleet': coal_fleet, 'cost': cost,
            'snapshots': len(sns), 'hourly': bool((w == 1).all()),
        }
        print(f'{run} {y}: demand {demand.sum():.1f} TWh, emissions {emis.sum():.1f} Mt, '
              f'cost excl. tax {cost["system_cost_excl_tax_bn"]:.1f} bn ZAR', flush=True)

    summary = {
        'run': run, 'source': C.source_stamp(run), 'extracted': time.strftime('%Y-%m-%d %H:%M'),
        'years': years, 'buses': [{'name': b, 'x': float(n.buses.x[b]), 'y': float(n.buses.y[b])} for b in buses],
        'groups': gen_groups, 'storage_groups': sto_groups, 'series': series,
        'has_coal_status': bool(has_status), 'year': per_year,
    }
    tmp = os.path.join(C.cache_dir(run), 'summary.json.tmp')
    with open(tmp, 'w') as f:
        json.dump(summary, f)
    os.replace(tmp, os.path.join(C.cache_dir(run), 'summary.json'))      # written last: marks the run as read
    print(f'{run}: done in {time.time() - t0:.0f} s', flush=True)


def regions():
    """Outlines of the supply regions (1 and 10 regions) as GeoJSON in degrees."""
    import geopandas as gpd
    out = {}
    for layer in ['1', '10']:
        r = gpd.read_file(C.REGIONS_GPKG, layer=layer)[['name', 'geometry']]
        r['geometry'] = r.geometry.simplify(0.02)
        out[layer] = json.loads(r.to_json())
    os.makedirs(C.CACHE, exist_ok=True)
    with open(os.path.join(C.CACHE, 'regions.json'), 'w') as f:
        json.dump(out, f)
    print('regions written', flush=True)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    regions() if sys.argv[1] == '--regions' else extract(sys.argv[1])
