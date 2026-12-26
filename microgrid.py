"""Deterministic single-bus dispatch research prototype. All quantities per interval."""
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import io
import math
import argparse
import csv
import json
from pathlib import Path
import numpy as np
import scipy
from scipy.optimize import linprog
from scipy.sparse import lil_matrix

@dataclass(frozen=True)
class Battery:
    capacity_kwh: float = 10.0
    power_kw: float = 4.0
    efficiency: float = 0.95  # one-way efficiency, not round-trip
    initial_fraction: float = 0.5
    throughput_eur_kwh: float = 0.005

    def validate(self):
        values = (self.capacity_kwh, self.power_kw, self.efficiency,
                  self.initial_fraction, self.throughput_eur_kwh)
        if not all(np.isfinite(values)) or self.capacity_kwh < 0 or self.power_kw < 0:
            raise ValueError('Battery capacity/power must be finite and nonnegative')
        if not 0 < self.efficiency <= 1 or not 0 <= self.initial_fraction <= 1:
            raise ValueError('Invalid efficiency or initial fraction')
        if self.throughput_eur_kwh <= 0:
            raise ValueError('Positive throughput penalty required')


def solve(load, pv, price, carbon, battery=Battery(), carbon_price=0.0, hours=1.0):
    """Minimize grid bill + battery throughput proxy + carbon valuation.

    load, pv: kWh per interval; price: EUR/kWh; carbon: kgCO2e/kWh;
    carbon_price: EUR/kgCO2e; hours: interval duration. No exports allowed.
    """
    battery.validate()
    arrays = [np.asarray(x, dtype=float) for x in (load, pv, price, carbon)]
    if any(x.ndim != 1 or len(x) == 0 for x in arrays):
        raise ValueError('Inputs must be nonempty one-dimensional arrays')
    n = len(arrays[0])
    if any(len(x) != n or not np.all(np.isfinite(x)) or np.any(x < 0) for x in arrays):
        raise ValueError('Inputs must have equal length, finite nonnegative values')
    if not np.isfinite(hours) or hours <= 0 or not np.isfinite(carbon_price) or carbon_price < 0:
        raise ValueError('Invalid interval or carbon price')
    load, pv, price, carbon = arrays
    # Blocks: grid, charge, discharge, curtailment, state-of-charge after interval.
    objective = np.zeros(5*n)
    objective[:n] = price + carbon_price*carbon
    objective[n:3*n] = battery.throughput_eur_kwh
    # Only 8*n equality coefficients are nonzero. Avoid quadratic
    # memory growth for longer horizons; HiGHS accepts sparse constraints.
    matrix = lil_matrix((2*n+1, 5*n), dtype=float)
    rhs = np.zeros(2*n+1)
    for t in range(n):
        matrix[t, t] = 1
        matrix[t, n+t] = -1
        matrix[t, 2*n+t] = 1
        matrix[t, 3*n+t] = -1
        rhs[t] = load[t] - pv[t]
        matrix[n+t, 4*n+t] = 1
        matrix[n+t, n+t] = -battery.efficiency
        matrix[n+t, 2*n+t] = 1/battery.efficiency
        if t:
            matrix[n+t, 4*n+t-1] = -1
        else:
            rhs[n+t] = battery.capacity_kwh*battery.initial_fraction
    matrix[-1, -1] = 1
    rhs[-1] = battery.capacity_kwh*battery.initial_fraction
    matrix = matrix.tocsr()
    bounds = ([(0, None)]*n + [(0, battery.power_kw*hours)]*(2*n)
              + [(0, float(v)) for v in pv] + [(0, battery.capacity_kwh)]*n)
    result = linprog(objective, A_eq=matrix, b_eq=rhs, bounds=bounds, method='highs')
    if not result.success:
        raise RuntimeError(f'Optimization failed: {result.message}')
    grid, charge, discharge, curtailed, soc = result.x.reshape(5, n)
    return {
        'dispatch': dict(grid=grid.tolist(), charge=charge.tolist(),
                         discharge=discharge.tolist(), curtailed=curtailed.tolist(), soc=soc.tolist()),
        'metrics': {
            'grid_kwh': float(grid.sum()), 'grid_bill_eur': float(grid @ price),
            'operational_grid_kgco2e': float(grid @ carbon),
            'throughput_cost_proxy_eur': float((charge.sum()+discharge.sum())*battery.throughput_eur_kwh),
            'objective_eur': float(result.fun), 'curtailed_kwh': float(curtailed.sum()),
            'maximum_equality_residual': float(np.abs(matrix @ result.x-rhs).max()),
        },
    }


def synthetic_day():
    """Invented pedagogical profiles: not measurements, forecasts, or French tariffs."""
    t = np.arange(24)
    load = 1.2 + 1.6*np.exp(-((t-19)/3)**2) + 0.7*np.exp(-((t-8)/2)**2)
    pv = np.maximum(0, 4*np.sin(np.pi*(t-6)/12))
    price = np.where((t >= 17) & (t <= 21), 0.35, 0.18)
    carbon = np.where((t >= 17) & (t <= 21), 0.35, 0.12)
    return load, pv, price, carbon


CSV_COLUMNS = ('timestamp_utc', 'load_kwh', 'pv_kwh', 'price_eur_per_kwh',
               'carbon_kgco2e_per_kwh')


def read_profile(path, interval_minutes):
    """Read a continuous UTC profile with explicit energy units; never impute."""
    if not isinstance(interval_minutes, int) or not 1 <= interval_minutes <= 1440:
        raise ValueError('Interval minutes must be an integer from 1 to 1440')
    raw = path.read_bytes()
    reader = csv.reader(io.StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
    if next(reader, None) != list(CSV_COLUMNS):
        raise ValueError('Expected CSV header: ' + ','.join(CSV_COLUMNS))
    timestamps = []
    values = []
    previous = None
    for row in reader:
        location = f'CSV line {reader.line_num}'
        if len(row) != len(CSV_COLUMNS):
            raise ValueError(f'{location}: expected five fields')
        try:
            timestamp = datetime.strptime(row[0], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
            # Enforce the documented canonical representation, including padding.
            if timestamp.strftime('%Y-%m-%dT%H:%M:%SZ') != row[0]:
                raise ValueError()
        except ValueError:
            raise ValueError(f'{location}: timestamp must be YYYY-MM-DDTHH:MM:SSZ (UTC)') from None
        if previous is not None and timestamp - previous != timedelta(minutes=interval_minutes):
            raise ValueError(f'{location}: timestamps must be strictly increasing at the declared interval; no gaps or duplicates')
        try:
            numbers = [float(x) for x in row[1:]]
        except ValueError:
            raise ValueError(f'{location}: invalid numeric field') from None
        if any(not math.isfinite(x) or x < 0 for x in numbers):
            raise ValueError(f'{location}: numeric fields must be finite and nonnegative')
        previous = timestamp
        timestamps.append(row[0])
        values.append(numbers)
    if not values:
        raise ValueError('CSV contains no intervals')
    inputs = tuple(np.asarray(values, dtype=float).T)
    return inputs, timestamps, sha256(raw).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('results'))
    parser.add_argument('--input-csv', type=Path, help='Continuous UTC profile, see README')
    parser.add_argument('--interval-minutes', type=int, help='Explicit interval length for --input-csv')
    args = parser.parse_args()
    if (args.input_csv is None) != (args.interval_minutes is None):
        parser.error('--input-csv and --interval-minutes must be supplied together')
    imported = args.input_csv is not None
    battery = Battery()
    if imported:
        try:
            for name in ('summary.json', 'dispatch.csv', 'profile.json'):
                target = args.output / name
                if (args.input_csv.resolve() == target.resolve() or
                        (target.exists() and args.input_csv.samefile(target))):
                    raise ValueError('Input CSV must not be an output file')
            inputs, timestamps, source_hash = read_profile(args.input_csv, args.interval_minutes)
        except (OSError, UnicodeError, csv.Error, ValueError) as exc:
            parser.error(str(exc))
        hours = args.interval_minutes / 60
    else:
        inputs = synthetic_day()
        timestamps = list(range(24))
        hours = 1.0
    scenarios = {
        'grid_only': (inputs[0], np.zeros(len(timestamps)), inputs[2], inputs[3], Battery(0, 0), 0),
        'solar_only': (*inputs, Battery(0, 0), 0),
        'solar_battery_cost': (*inputs, battery, 0),
        'solar_battery_carbon': (*inputs, battery, 0.2),
    }
    results = {name: solve(*params, hours=hours) for name, params in scenarios.items()}
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output/'summary.json').write_text(json.dumps(results, indent=2)+'\n', encoding='utf-8')
    with (args.output/'dispatch.csv').open('w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        header = ['scenario', 'timestamp_utc' if imported else 'hour', 'load_kwh', 'pv_kwh',
                  'grid_kwh', 'charge_kwh', 'discharge_kwh', 'curtailed_kwh', 'soc_kwh']
        if imported:
            header += list(CSV_COLUMNS[3:])
        writer.writerow(header)
        for name, result in results.items():
            for t, timestamp in enumerate(timestamps):
                row = [name, timestamp, scenarios[name][0][t], scenarios[name][1][t],
                       *[result['dispatch'][key][t] for key in ('grid','charge','discharge','curtailed','soc')]]
                if imported:
                    row += [inputs[2][t], inputs[3][t]]
                writer.writerow(row)
    # Always mark source kind so rerunning synthetic data into a prior output
    # directory cannot silently leave imported-profile provenance behind.
    profile = {
        'source_kind': 'user_provided_csv' if imported else 'synthetic_day',
        'software_versions': {'numpy': np.__version__, 'scipy': scipy.__version__},
        'input_sha256': source_hash if imported else None,
        'interval_minutes': args.interval_minutes if imported else 60,
        'interval_count': len(timestamps),
        'first_interval_start_utc': timestamps[0] if imported else None,
        'last_interval_start_utc': timestamps[-1] if imported else None,
        'battery_scenarios': {name: asdict(params[4]) for name, params in scenarios.items()},
        'carbon_price_eur_per_kgco2e': {name: params[5] for name, params in scenarios.items()},
        'interpretation': 'Perfect-foresight scenario, not a measured saving or investment forecast.',
    }
    (args.output/'profile.json').write_text(json.dumps(profile, indent=2)+'\n', encoding='utf-8')
    for name, result in results.items():
        m = result['metrics']
        print(f"{name:26s} bill={m['grid_bill_eur']:.2f} EUR | grid emissions={m['operational_grid_kgco2e']:.2f} kgCO2e")


if __name__ == '__main__':
    main()
