"""Run paired experiments and write incremental aggregate tables."""

import csv
from pathlib import Path
import xml.etree.ElementTree as ET

from .config import scenario_grid
from .controller import CONTROLLERS, write_controller
from .demand import InfeasibleSchedule, build_schedule, summarize_schedule, write_demand
from .evaluation import evaluate_run
from .network import build_network
from .runner import run_sumo

COMPARISON_METRICS = ('average_delay_s', 'average_queue_vehicles', 'average_travel_time_s', 'completion_rate')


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
                   keep_raw=True, progress=None):
    """Run both controllers for each requested scenario and keep status for failed runs."""
    scenarios = scenario_grid(config) if scenarios is None else list(scenarios)
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    base_network = build_network(config, directory / 'network', netconvert)
    networks = {controller: write_controller(base_network, config, controller) for controller in CONTROLLERS}
    statuses, metrics, comparisons = [], [], []
    for scenario in scenarios:
        scenario_dir = directory / scenario['scenario_id']
        try:
            vehicles, details = build_schedule(config, scenario)
        except InfeasibleSchedule as error:
            statuses.append({**scenario, 'run_status': 'infeasible', 'reason': str(error)})
        else:
            routes = write_demand(config, vehicles, scenario_dir / 'demand.rou.xml')
            write_table(scenario_dir / 'hourly_schedule.csv', details)
            write_table(scenario_dir / 'scheduled_features.csv', [{**scenario, **summarize_schedule(details)}])
            by_controller, errors = {}, []
            for controller, network in networks.items():
                try:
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
                for period, fixed in by_controller['fixed'].items():
                    actuated = by_controller['actuated'][period]
                    differences = {f'{key}_fixed_minus_actuated': fixed[key] - actuated[key]
                                   if fixed[key] is not None and actuated[key] is not None else None
                                   for key in COMPARISON_METRICS}
                    comparisons.append({**scenario, 'period': period, **differences})
            statuses.append({**scenario, 'run_status': 'failed' if errors else 'completed',
                             'reason': ' | '.join(errors)})
        write_table(directory / 'status.csv', statuses)
        write_table(directory / 'metrics.csv', metrics)
        write_table(directory / 'comparison.csv', comparisons)
        if progress is not None:
            progress(statuses[-1])
    return {'status': statuses, 'metrics': metrics, 'comparison': comparisons}
