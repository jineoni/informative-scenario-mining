"""Generate Phase 5 Approach A scenarios from observed percentile ranges."""

from math import nextafter
from random import Random

from .sumo_pipeline.config import load_config
from .sumo_pipeline.demand import approach_windows

# Notebook 09 pooled P10–P90. Notebook 10 supplies A from hourly positive
# acceleration P95 at the four intersections. Turning values are proportions.
OBSERVED_RANGES = {
    'Q': (65.0, 2061.2),
    'D': (-1.0, 0.9694),
    'P': (0.9919, 1.2998),
    'B': (0.0, 1.0),
    'A': (0.4266, 1.8418),
    'left': (0.0, 0.3333),
    'through': (0.2498, 1.0),
    'right': (0.0, 0.5),
}


def latin_hypercube(n, columns, seed):
    """Draw one uniform value in every stratum of each unit-cube column."""
    random = Random(seed)
    coordinates = {}
    for name in columns:
        values = [(index + random.random()) / n for index in range(n)]
        random.shuffle(values)
        coordinates[name] = values
    return coordinates


def scale(coordinate, lower, upper):
    return lower + coordinate * (upper - lower)


def turning_proportions(left_coordinate, through_coordinate):
    """Map two coordinates into the bounded three-movement simplex."""
    left_min, left_max = OBSERVED_RANGES['left']
    through_min, through_max = OBSERVED_RANGES['through']
    right_min, right_max = OBSERVED_RANGES['right']

    left = scale(left_coordinate, max(left_min, 1 - through_max - right_max),
                 min(left_max, 1 - through_min - right_min))
    through = scale(through_coordinate, max(through_min, 1 - left - right_max),
                    min(through_max, 1 - left - right_min))
    return [100 * left, 100 * through, 100 * (1 - left - through)]


def platooning_lower_bound(config, scenario):
    """Find the smallest B that fits every baseline departure interval."""
    short_gap = config['short_gap_s']
    long_gap = config['headway_threshold_s'] + 1
    lower = OBSERVED_RANGES['B'][0]
    for _, _, duration, counts in approach_windows(config, scenario):
        span = duration - long_gap
        for count in counts:
            gaps = count - 1
            excess = gaps * long_gap - span
            if gaps <= 0 or excess <= 0:
                continue
            # Replacing a long gap with a short one saves long_gap - short_gap.
            saving = long_gap - short_gap
            required_short = (excess + saving - 1) // saving
            if required_short > gaps:
                raise ValueError(f"{scenario['scenario_id']}: demand cannot fit even at B=1.")
            # Baseline rounds the requested short-gap count with floor(B*gaps + 0.5).
            cutoff = (required_short - 0.5) / gaps
            lower = max(lower, nextafter(cutoff, 1.0))
    return lower


def generate_scenarios(n, seed):
    """Return an independent SUMO config and n constraint-aware LHS scenarios.

    Q, D, P and A scale directly from their LHS coordinates. B scales within
    its feasible interval given Q, D and P. Two coordinates represent r.
    Stratification applies to the unit-cube coordinates before these mappings.
    """
    if type(n) is not int or n < 1:
        raise ValueError('n must be a positive integer.')
    if type(seed) is not int:
        raise ValueError('seed must be an integer.')

    config = load_config()
    config['turning_profiles'] = {}
    direct_features = ('Q', 'D', 'P', 'A')
    coordinates = latin_hypercube(n, (*direct_features, 'B', 'left', 'through'), seed)
    scenarios = []
    for index in range(n):
        scenario_id = f'lhs_{index + 1:04d}'
        scenario = {'scenario_id': scenario_id}
        for feature in direct_features:
            scenario[feature] = scale(coordinates[feature][index], *OBSERVED_RANGES[feature])
        scenario['B'] = scale(coordinates['B'][index], platooning_lower_bound(config, scenario),
                              OBSERVED_RANGES['B'][1])
        config['turning_profiles'][scenario_id] = turning_proportions(
            coordinates['left'][index], coordinates['through'][index],
        )
        scenario['r'] = scenario_id
        scenarios.append(scenario)
    return config, scenarios
