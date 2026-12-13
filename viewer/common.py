"""Shared settings of the run viewer: paths, technology groups, run list and run descriptions."""
import glob
import json
import os
import sys
from datetime import datetime

import pandas as pd

RSA = '/beegfs/scratch/agma/pypsa-rsa'
WORK = '/beegfs/scratch/agma'                       # p0_runs.py, p0_cost_accounting.py
RESULTS = f'{RSA}/results/Coal_Flexibilisation'
OPTION = 'LC'                                       # only full hourly runs are shown
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cache')
REGIONS_GPKG = f'{RSA}/data/rsa_supply_regions.gpkg'
EMIS_XLSX = f'{RSA}/scenarios/Coal_Flexibilisation/sub_scenarios/emissions.xlsx'
# scenario files: the model's own file and the files of the later run sets (test files are skipped)
DEFINITION_FILES = [f'{RSA}/scenarios/Coal_Flexibilisation/scenarios_to_run.xlsx',
                    f'{WORK}/iew_paper_outputs/*_runs_*/scenarios_*.xlsx']
CACHE_VERSION = 6                                   # raise to force a new read of all runs

# display group -> (carriers, colour); order = stacking order of the charts, bottom to top
GROUPS = {
    'Nuclear':               (['nuclear'], '#c44fc0'),
    'Coal':                  (['coal'], '#7a4a1e'),
    'Sasol coal':            (['sasol_coal'], '#a9795a'),
    'Sasol gas':             (['sasol_gas'], '#cfa27a'),
    'Hydro':                 (['hydro'], '#3f6fb5'),
    'Hydro import (HVDC)':   (['hydro_import'], '#5d8fd6'),
    'Bioenergy':             (['bioenergy'], '#3f9b3a'),
    'RMIPPP':                (['rmippp'], '#9ccf9a'),
    'Wind':                  (['wind', 'wind_low'], '#5b93d8'),
    'CSP':                   (['solar_csp'], '#7fa890'),
    'Solar PV (utility)':    (['solar_pv', 'solar_pv_low'], '#f7e03c'),
    'Solar PV (rooftop)':    (['solar_pv_rooftop'], '#f4b63f'),
    'CCGT (gas)':            (['ccgt_steam'], '#e8873a'),
    'OCGT (gas)':            (['ocgt_gas'], '#e3b37a'),
    'OCGT (gas/H2 blend)':   (['ocgt_gas_h2_40', 'ocgt_gas_h2_45', 'ocgt_gas_h2_50', 'ocgt_gas_h2_55',
                               'ocgt_gas_h2_60'], '#c2a5cf'),
    'OCGT (diesel)':         (['ocgt_diesel'], '#9a9a9a'),
    'Pumped storage':        (['phs'], '#2f6b66'),
    'Battery 1h':            (['battery_1h'], '#5fe0e0'),
    'Battery 4h':            (['battery_4h'], '#3cc4c4'),
    'Battery 8h':            (['battery_8h'], '#1f9a9a'),
    'Load shedding':         (['load_shedding'], '#e03131'),
}
CARRIER_TO_GROUP = {c: g for g, (cs, _) in GROUPS.items() for c in cs}
OTHER_COLOUR = '#c8ccd1'                            # carriers that are not listed above keep their own name


def group_of(carrier):
    return CARRIER_TO_GROUP.get(carrier, str(carrier))


def colours():
    return {g: c for g, (_, c) in GROUPS.items()}


# --------------------------------------------------------------------------------------
# runs on disk
# --------------------------------------------------------------------------------------
def solved_path(run):
    return f'{RESULTS}/{run}/{OPTION}/networks/solved.nc'


def runs_on_disk():
    return sorted(r for r in os.listdir(RESULTS) if os.path.exists(solved_path(r)))


def source_stamp(run):
    st = os.stat(solved_path(run))
    return {'mtime': int(st.st_mtime), 'size': st.st_size, 'cache_version': CACHE_VERSION}


def cache_dir(run):
    return os.path.join(CACHE, run)


def cached_summary(run):
    """Summary of a run if it has been read and solved.nc has not changed since, else None."""
    path = os.path.join(cache_dir(run), 'summary.json')
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            s = json.load(f)
        return s if s.get('source') == source_stamp(run) else None
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------------------
# scenario definitions and descriptions
# --------------------------------------------------------------------------------------
def definition_files():
    files = []
    for pattern in DEFINITION_FILES:
        files += sorted(glob.glob(pattern))
    return [f for f in files if '_test' not in os.path.basename(f) and not os.path.basename(f).startswith('~$')]


def definitions():
    """Scenario definitions of all scenario files, one row per scenario; a later file wins."""
    frames = []
    for f in definition_files():
        d = pd.read_excel(f, sheet_name='scenario_definition')
        d = d[d['index'].notna()].set_index('scenario').drop(columns='index')
        d['definition_file'] = f
        frames.append(d)
    d = pd.concat(frames)
    return d[~d.index.duplicated(keep='last')]


def tax_paths():
    t = pd.read_excel(EMIS_XLSX, sheet_name='carbon_tax', index_col=0)
    return t[[c for c in t.columns if isinstance(c, int)]]


def tax_rate(tax, row, year):
    """Carbon tax [ZAR/t] of a tax row in a year; 0 for 'none'; None if the row is unknown."""
    if row is None or str(row).strip().lower() in ('none', 'nan', ''):
        return 0.0
    if row not in tax.index or year not in tax.columns:
        return None
    return float(tax.loc[row, year])


def paper_runs():
    """Folders of the main paper scenarios, read from p0_runs.py (the list the paper scripts use)."""
    try:
        sys.path.insert(0, WORK)
        import p0_runs
        return [p0_runs.folder(s) for s in p0_runs.PAPER_SCENARIOS]
    except Exception:
        return []


def family_of(run):
    prefix = run.split('_')[0]
    return prefix[:-3] if prefix.endswith('Y50') else prefix


def _years(r):
    return [int(float(y)) for y in str(r.get('simulation_years', '')).split(',') if y.strip()]


def _has(v):
    return v is not None and not (isinstance(v, float) and pd.isna(v)) and str(v).strip() not in ('', 'nan')


def describe(run, r, tax, main):
    """Texts for one run, built from its row of the scenario file only."""
    years = _years(r)
    regions = int(float(r['regions'])) if _has(r.get('regions')) else None
    uc = _has(r.get('unit_committment')) and int(float(r['unit_committment'])) == 1
    endo = _has(r.get('endogenous_coal_decom')) and int(float(r['endogenous_coal_decom'])) == 1
    flex = str(r.get('dispatch_coal_flex', ''))
    row = r.get('carbon_tax') if _has(r.get('carbon_tax')) else 'none'
    reinvest = str(r.get('carbon_constraints', '')) == 'CT_REINVEST'

    # carbon tax
    rates = {y: tax_rate(tax, row, y) for y in years}
    if str(row).lower() == 'none':
        tax_text, tax_short = 'none', 'no tax'
    else:
        parts = [f'{rates[y]:,.0f} in {y}' for y in years if rates[y]]
        tax_text = f'{row} [R/tCO2]: ' + (', '.join(parts) if parts else 'no rate in the years of the run')
        tax_short = f'tax {row}'

    # coal
    if not uc:
        retire_text, flex_text = 'no unit commitment', 'no unit commitment'
    else:
        retire_text = ('fixed schedule, and the model may retire units earlier' if endo
                       else 'fixed schedule only')
        msl = f', minimum load {float(r["override_coal_msl"]):.0%} of capacity' if _has(r.get('override_coal_msl')) else ''
        flex_text = {'SL_0': 'no starts within the year: a unit that is not retired stays online all year',
                     'SL_1': 'one start per unit and year'}.get(flex, flex) + msl

    # reinvestment floor
    re_text, re_short = '', ''
    if reinvest:
        frac = float(r['reinvest_fraction']) if _has(r.get('reinvest_fraction')) else None
        lump = str(r.get('reinvest_rule', '')).strip().lower() == 'lumpsum'
        rule = 'total investment' if lump else 'annualised investment'
        ref = r.get('reinvest_reference') if _has(r.get('reinvest_reference')) else run[:run.rindex('_R')]
        re_text = f'{frac:.0%} of the carbon tax revenue of {ref}' if frac is not None else f'reference {ref}'
        re_text += f', rule: {rule}'
        if _has(r.get('reinvest_tax_path')):
            re_text += f', tax path {r["reinvest_tax_path"]}'
        if _has(r.get('reinvest_until')):
            re_text += f', floors up to {int(float(r["reinvest_until"]))}'
        re_short = f', reinvestment {frac:.0%}' if frac is not None else ', reinvestment'
        if _has(r.get('reinvest_until')) and years and int(float(r['reinvest_until'])) < years[-1]:
            re_short += f' up to {int(float(r["reinvest_until"]))}'

    words = ['No carbon tax.' if tax_short == 'no tax' else f'Carbon tax {tax_text}.']
    if reinvest:
        words.append(f'Reinvestment floor for new wind and solar: {re_text}.')
    if uc:
        words.append('Coal may retire early.' if endo else 'Coal retires on the fixed schedule only.')
        words.append('No coal starts within the year.' if flex == 'SL_0' else
                     'One coal start per unit and year.' if flex == 'SL_1' else f'Coal starts: {flex}.')
    else:
        words.append('No unit commitment.')
    if _has(r.get('extendable_max_annual')) and str(r['extendable_max_annual']) != 'UNC':
        words.append(f'Annual build limits: {r["extendable_max_annual"]}.')

    where = 'National' if regions == 1 else f'{regions} regions'
    label = (f'{where} to {years[-1] if years else "?"}, '
             f'{"endogenous" if endo else "fixed"} coal retirement'
             f'{", one coal start per year" if flex == "SL_1" else ""}: {tax_short}{re_short}')
    role = 'Main paper' if run in main else (
        f'Sensitivity, {regions} region' + ('s' if regions and regions > 1 else ''))
    return {'label': label, 'role': role, 'description': ' '.join(words), 'carbon_tax': tax_text,
            'coal_retirement': retire_text, 'coal_flexibility': flex_text,
            'reinvestment': re_text, 'regions': regions, 'years': years,
            'tax_row': str(row), 'tax_rates': {str(y): rates[y] for y in years}}


def run_list():
    """All runs on disk with their description, in display order."""
    defs, tax, main = definitions(), tax_paths(), paper_runs()
    out = []
    for run in runs_on_disk():
        st = os.stat(solved_path(run))
        item = {'run': run, 'family': family_of(run), 'cached': cached_summary(run) is not None,
                'solved': datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d'),
                'size_MB': round(st.st_size / 1e6)}
        stats = f'{RESULTS}/{run}/{OPTION}/outputs/run_stats.json'
        if os.path.exists(stats):
            try:
                item['code_version'] = json.load(open(stats)).get('git_commit', '')
            except ValueError:
                pass
        if run in defs.index:
            r = defs.loc[run]
            item.update(describe(run, r, tax, main))
            item['settings'] = {k: (None if not _has(v) else (v.item() if hasattr(v, 'item') else v))
                                for k, v in r.items()}
        else:
            item.update({'label': 'not in the scenario files', 'role': 'not in the scenario files',
                         'description': '', 'settings': {}})
        out.append(item)
    fams = []
    for i in out:
        if i['family'] not in fams:
            fams.append(i['family'])
    out.sort(key=lambda i: (0 if i['role'] == 'Main paper' else 1,
                            main.index(i['run']) if i['run'] in main else 0, fams.index(i['family'])))
    return out
