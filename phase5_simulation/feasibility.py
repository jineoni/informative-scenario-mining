"""Verify generated scenarios separately before launching SUMO."""

from math import isclose

from .lhs_scenario_generation import OBSERVED_RANGES
from .sumo_pipeline.demand import build_schedule


def validate_scenarios(config, scenarios):
    """Raise with scenario IDs if a percentile bound or baseline check fails."""
    failures = []
    for scenario in scenarios:
        scenario_id = scenario['scenario_id']
        try:
            for feature in ('Q', 'D', 'P', 'B', 'A'):
                lower, upper = OBSERVED_RANGES[feature]
                if not lower <= scenario[feature] <= upper:
                    raise ValueError(f'{feature} is outside its percentile range.')
            proportions = config['turning_profiles'][scenario['r']]
            if len(proportions) != 3 or not isclose(sum(proportions), 100.0, abs_tol=1e-9):
                raise ValueError('Turning proportions must sum to 100%.')
            for movement, percentage in zip(('left', 'through', 'right'), proportions):
                lower, upper = OBSERVED_RANGES[movement]
                if not lower - 1e-12 <= percentage / 100 <= upper + 1e-12:
                    raise ValueError(f'{movement} share is outside its percentile range.')
            build_schedule(config, scenario, include_vehicles=False)
        except (KeyError, ValueError) as error:
            failures.append(f'{scenario_id}: {error}')
    if failures:
        raise ValueError('Scenario feasibility check failed:\n' + '\n'.join(failures))
    return len(scenarios)
