"""Run paired experiments and write incremental aggregate tables."""

import csv
import hashlib
import json
from concurrent.futures import ProcessPoolExecutor, wait, FIRST_COMPLETED
from itertools import combinations
import multiprocessing
from pathlib import Path
import xml.etree.ElementTree as ET

from .config import scenario_grid
from .controller import CONTROLLERS, write_controller
from .demand import InfeasibleSchedule, build_schedule, summarize_schedule, write_demand
from .evaluation import evaluate_run
from .network import build_network
from .runner import run_sumo

COMPARISON_METRICS = ('average_delay_s', 'average_queue_vehicles', 'average_travel_time_s')


def _run_partition(config, directory, scenarios, sumo, netconvert, keep_raw, rl_policy):
    # Load the frozen policy once per worker, not once per scenario.
    if rl_policy is not None:
        from stable_baselines3 import PPO
        import torch
        torch.set_num_threads(1)  # Tiny policy inference shares CPUs with SUMO workers.
        rl_policy = PPO.load(rl_policy, device='cpu')
    return run_experiment(config, directory, scenarios, sumo=sumo, netconvert=netconvert,
                          keep_raw=keep_raw, rl_policy=rl_policy)


def run_parallel_experiment(config, output_dir, scenarios, *, rl_policy, workers=4,
                            sumo='sumo', netconvert='netconvert', keep_raw=False,
                            progress=None, resume=False):
    """Run independent scenario partitions; preserve identical per-scenario comparisons."""
    scenarios = list(scenarios)
    if workers < 1 or not isinstance(rl_policy, (str, Path)):
        raise ValueError('Provide positive workers and a saved frozen policy path.')
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    manifest = {'config': config,
                'policy_sha256': hashlib.sha256(Path(rl_policy).read_bytes()).hexdigest()}
    manifest_path = directory / 'experiment_manifest.json'
    previous = {name: [] for name in ('status', 'metrics', 'comparison')}
    if resume:
        if not manifest_path.is_file() or json.loads(manifest_path.read_text()) != manifest:
            raise ValueError('Resume requires the same experiment config and frozen policy.')
        text_fields = {'scenario_id', 'r', 'period', 'controller', 'run_status', 'reason'}
        for name in previous:
            source = directory / f'{name}.csv'
            if source.is_file() and source.stat().st_size:
                with source.open(newline='') as stream:
                    previous[name] = [
                        {key: value if key in text_fields else json.loads(value) if value else None
                         for key, value in row.items()} for row in csv.DictReader(stream)]
        allowed = {row['scenario_id'] for row in scenarios}
        previous['status'] = [row for row in previous['status']
                              if row['scenario_id'] in allowed
                              and row['run_status'] in ('completed', 'infeasible')]
        finished = {row['scenario_id'] for row in previous['status']}
        successful = {row['scenario_id'] for row in previous['status']
                      if row['run_status'] == 'completed'}
        for name in ('metrics', 'comparison'):
            previous[name] = [row for row in previous[name] if row['scenario_id'] in successful]
        scenarios = [row for row in scenarios if row['scenario_id'] not in finished]
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
    if not scenarios:
        return previous
    partitions = [scenarios[i::workers] for i in range(workers)]
    prefix = 'resumed_part' if resume else 'part'
    paths = [directory / f'{prefix}_{i + 1:02d}' for i, rows in enumerate(partitions) if rows]
    for path in paths:
        for name in ('status', 'metrics', 'comparison'):
            (path / f'{name}.csv').unlink(missing_ok=True)
    completed = []
    reported = {row['scenario_id'] for row in previous['status']}
    with ProcessPoolExecutor(max_workers=workers,
                             mp_context=multiprocessing.get_context('spawn')) as pool:
        pending = {pool.submit(_run_partition, config, str(path), rows, sumo, netconvert,
                               keep_raw, str(Path(rl_policy).resolve()))
                   for path, rows in zip(paths, [rows for rows in partitions if rows])}
        while pending:
            done, pending = wait(pending, timeout=10, return_when=FIRST_COMPLETED)
            completed.extend(future.result() for future in done)
            # Worker CSV updates are atomic. Refresh aggregate progress while they run.
            for name in ('status', 'metrics', 'comparison'):
                rows = list(previous[name])
                for path in paths:
                    source = path / f'{name}.csv'
                    if source.is_file() and source.stat().st_size:
                        with source.open(newline='') as stream:
                            rows.extend(csv.DictReader(stream))
                rows.sort(key=lambda row: (row['scenario_id'], row.get('period', ''),
                                           row.get('controller', '')))
                write_table(directory / f'{name}.csv', rows)
                if name == 'status' and progress is not None:
                    for row in rows:
                        if row['scenario_id'] not in reported:
                            progress(row)
                            reported.add(row['scenario_id'])
    result = {name: sorted(previous[name] + [row for part in completed for row in part[name]],
                           key=lambda row: (row['scenario_id'], row.get('period', ''),
                                            row.get('controller', '')))
              for name in ('status', 'metrics', 'comparison')}
    for name, rows in result.items():
        write_table(directory / f'{name}.csv', rows)
    return result


def write_table(path, rows):
    rows = list(rows)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', newline='') as stream:
        if rows:
            writer = csv.DictWriter(stream, fieldnames=list(dict.fromkeys(key for row in rows for key in row)))
            writer.writeheader()
            writer.writerows(rows)
    temporary.replace(path)


def screen_scenarios(config):
    rows = []
    for scenario in scenario_grid(config):
        try:
            _, details = build_schedule(config, scenario, include_vehicles=False)
            rows.append({**scenario, 'schedule_status': 'feasible', 'reason': '', **summarize_schedule(details)})
        except InfeasibleSchedule as error:
            rows.append({**scenario, 'schedule_status': 'infeasible', 'reason': str(error)})
    return rows


def run_experiment(config, output_dir, scenarios=None, *, sumo='sumo', netconvert='netconvert',
                   keep_raw=True, progress=None, rl_policy=None):
    """Compare baselines, plus a frozen RL policy when provided, on identical routes."""
    scenarios = scenario_grid(config) if scenarios is None else list(scenarios)
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    base_network = build_network(config, directory / 'network', netconvert)
    controllers = CONTROLLERS if rl_policy is not None else ('fixed', 'actuated')
    networks = {controller: write_controller(base_network, config, controller) for controller in controllers}
    statuses, metrics, comparisons = [], [], []
    for scenario in scenarios:
        scenario_dir = directory / scenario['scenario_id']
        try:
            vehicles, details = build_schedule(config, scenario)
        except InfeasibleSchedule as error:
            statuses.append({**scenario, 'run_status': 'infeasible', 'reason': str(error)})
        else:
            routes = write_demand(config, vehicles, scenario_dir / 'demand.rou.xml',
                                  acceleration=scenario['A'])
            write_table(scenario_dir / 'hourly_schedule.csv', details)
            write_table(scenario_dir / 'scheduled_features.csv', [{**scenario, **summarize_schedule(details)}])
            by_controller, errors = {}, []
            for controller, network in networks.items():
                try:
                    if controller == 'rl':
                        from .rl import run_rl_policy
                        run = run_rl_policy(network, routes, config, scenario_dir / controller,
                                            scenario, rl_policy, sumo=sumo)
                    else:
                        run = run_sumo(network, routes, config, scenario_dir / controller, sumo)
                except RuntimeError as error:
                    errors.append(f'{controller}: {error}')
                    continue
                try:
                    rows, approaches = evaluate_run(run, network, vehicles, config)
                except (EOFError, OSError, ValueError, ET.ParseError) as error:
                    errors.append(f'{controller}: {error}')
                    continue
                write_table(run / 'headways_by_approach.csv', approaches)
                if not keep_raw:
                    for filename in ('fcd.xml.gz', 'tripinfo.xml.gz'):
                        (run / filename).unlink()
                metrics.extend({**scenario, 'controller': controller, **row} for row in rows)
                by_controller[controller] = {row['period']: row for row in rows}
            if not errors:
                for period in by_controller['fixed']:
                    differences = {}
                    for first, second in combinations(controllers, 2):
                        left, right = by_controller[first][period], by_controller[second][period]
                        differences.update({f'{key}_{first}_minus_{second}': left[key] - right[key]
                                            if left[key] is not None and right[key] is not None else None
                                            for key in COMPARISON_METRICS})
                    comparisons.append({**scenario, 'period': period, **differences})
            statuses.append({**scenario, 'run_status': 'failed' if errors else 'completed',
                             'reason': ' | '.join(errors)})
        write_table(directory / 'status.csv', statuses)
        write_table(directory / 'metrics.csv', metrics)
        write_table(directory / 'comparison.csv', comparisons)
        if progress is not None:
            progress(statuses[-1])
    return {'status': statuses, 'metrics': metrics, 'comparison': comparisons}
