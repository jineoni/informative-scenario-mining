"""Phase 3 settings, local clock periods, and scenario grid."""

from itertools import product
import json
from math import isfinite
from pathlib import Path

DEFAULT_CONFIG = Path(__file__).parent / 'configs' / 'default.json'
HOUR_SECONDS = 3600
DAY_SECONDS = 24 * HOUR_SECONDS
PERIODS = ('peak', 'daytime_off_peak', 'evening_overnight')
PEAK, OFF_PEAK, NIGHT = PERIODS


def period_at_hour(hour):
    if 6 <= hour < 10 or 15 <= hour < 19:
        return PEAK
    if 10 <= hour < 15:
        return OFF_PEAK
    return NIGHT


def load_config(path=DEFAULT_CONFIG):
    config = json.loads(Path(path).read_text())
    for key, lower, upper in (
        ('demand_vph', 1, float('inf')),
        ('directional_imbalance', -1, 1),
        ('peak_to_off_peak', 0, float('inf')),
        ('platooning', 0, 1),
        ('acceleration_mps2', 0, float('inf')),
    ):
        values = config[key]
        if not values or len(set(values)) != len(values) or not all(
            isfinite(value) and lower <= value <= upper for value in values
        ):
            raise ValueError(f'Invalid levels for {key}.')
    if min(config['acceleration_mps2']) <= 0:
        raise ValueError('Acceleration levels must be positive.')
    stride = config.get('scenario_id_acceleration_stride', len(config['acceleration_mps2']))
    if type(stride) is not int or stride < len(config['acceleration_mps2']):
        raise ValueError('Scenario ID stride must cover all acceleration levels.')
    if min(config['peak_to_off_peak']) <= 0 or not config['turning_profiles']:
        raise ValueError('Provide positive peak ratios and at least one turning profile.')
    for name, weights in config['turning_profiles'].items():
        if len(weights) != 3 or any(not isfinite(w) or w < 0 for w in weights) or sum(weights) != 100:
            raise ValueError(f'{name} must have three nonnegative percentages summing to 100.')
    for key in ('warmup_s', 'drain_s', 'short_gap_s', 'headway_threshold_s', 'fixed_green_s',
                'min_green_s', 'max_green_s', 'yellow_s', 'all_red_s', 'seed'):
        if type(config[key]) is not int or config[key] <= 0:
            raise ValueError(f'{key} must be a positive integer.')
    for key in ('night_to_daytime', 'arm_length_m', 'speed_limit_kmh', 'max_gap_s', 'detector_gap_s',
                'halt_speed_mps', 'observation_distance_m', 'queue_line_buffer_m'):
        if not isfinite(config[key]) or config[key] <= 0:
            raise ValueError(f'{key} must be positive and finite.')
    if config['short_gap_s'] > config['headway_threshold_s']:
        raise ValueError('Short gap exceeds the short-headway threshold.')
    if not config['min_green_s'] <= config['fixed_green_s'] <= config['max_green_s']:
        raise ValueError('Use min green <= fixed green <= max green.')
    rl = config['rl']
    durations = rl['green_durations_s']
    if durations != list(range(config['min_green_s'], config['max_green_s'] + 1, 5)):
        raise ValueError('RL green durations must cover min to max green in 5 s increments.')
    for key in ('train_scenarios', 'validation_scenarios', 'split_seed', 'total_timesteps',
                'checkpoint_timesteps', 'n_steps', 'batch_size', 'n_epochs'):
        if type(rl[key]) is not int or rl[key] <= 0:
            raise ValueError(f'rl.{key} must be a positive integer.')
    if not isfinite(rl['learning_rate']) or rl['learning_rate'] <= 0:
        raise ValueError('RL learning rate must be positive.')
    if rl['batch_size'] > rl['n_steps'] or rl['n_steps'] % rl['batch_size']:
        raise ValueError('RL batch size must divide n_steps.')
    return config


def scenario_grid(config):
    levels = product(config['demand_vph'], config['directional_imbalance'],
                     config['turning_profiles'], config['peak_to_off_peak'], config['platooning'])
    # Keep completed scenario IDs when the final acceleration level is removed.
    stride = config.get('scenario_id_acceleration_stride', len(config['acceleration_mps2']))
    return [
        {'scenario_id': f'scenario_{index * stride + slot + 1:03d}',
         'Q': q, 'D': d, 'r': r, 'P': p, 'B': b, 'A': a}
        for index, (q, d, r, p, b) in enumerate(levels)
        for slot, a in enumerate(config['acceleration_mps2'])
    ]


def hourly_rates(config, scenario):
    # Q is the full-day mean; retain the existing night/daytime multiplier.
    daytime = 24 * scenario['Q'] / (13 + 11 * config['night_to_daytime'])
    off_peak = 13 * daytime / (8 * scenario['P'] + 5)
    return {
        PEAK: off_peak * scenario['P'],
        OFF_PEAK: off_peak,
        NIGHT: config['night_to_daytime'] * daytime,
    }
