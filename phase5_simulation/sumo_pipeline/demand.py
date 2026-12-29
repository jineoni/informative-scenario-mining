"""Build and validate individual vehicle schedules for a local-clock day."""

from collections import Counter
from math import floor
from pathlib import Path
import xml.etree.ElementTree as ET

from .config import HOUR_SECONDS, OFF_PEAK, PEAK, hourly_rates, period_at_hour
from .network import ARMS, DESTINATIONS, MOVEMENTS, ROAD_NAMES


class InfeasibleSchedule(ValueError):
    """The requested hourly departures and gap mix cannot fit."""


def allocate(total, weights, tie_offset=0):
    exact = [total * weight / sum(weights) for weight in weights]
    counts = [floor(value) for value in exact]
    order = sorted(range(len(counts)), key=lambda i: (counts[i] - exact[i], (i - tie_offset) % len(counts)))
    for index in order[:total - sum(counts)]:
        counts[index] += 1
    return counts


def departure_times(count, start, duration, target, short_gap, threshold):
    if count < 2:
        return [start + duration // 2] if count else []
    gaps = count - 1
    short_count = floor(target * gaps + 0.5)
    long_count = gaps - short_count
    minimum_long = threshold + 1

    # Reserve room at interval boundaries so adjacent hours do not create short gaps.
    margin = minimum_long // 2
    span = duration - minimum_long
    if short_count * short_gap + long_count * minimum_long > span:
        raise InfeasibleSchedule(
            f'{count} vehicles in {duration} s require more time at B={target:.0%}.'
        )
    if not long_count:
        first = start + (duration - gaps * short_gap) // 2
        return [first + index * short_gap for index in range(count)]
    long_gap, extra = divmod(span - short_count * short_gap, long_count)
    times = [start + margin]
    long_index = 0
    for index in range(gaps):
        before = (index * short_count + gaps // 2) // gaps
        after = ((index + 1) * short_count + gaps // 2) // gaps
        if after > before:
            gap = short_gap
        else:
            gap = long_gap + ((long_index + 1) * extra // long_count - long_index * extra // long_count)
            long_index += 1
        times.append(times[-1] + gap)
    return times


def approach_windows(config, scenario):
    """Yield the baseline's departure counts for every approach and interval."""
    rate = hourly_rates(config, scenario)
    periods = [period_at_hour(hour) for hour in range(24)]
    daytime_hours = [hour for hour, period in enumerate(periods) if period in (PEAK, OFF_PEAK)]
    night_hours = [hour for hour in range(24) if hour not in daytime_hours]
    hour_counts = [0] * 24
    for hours in (daytime_hours, night_hours):
        weights = [rate[periods[hour]] for hour in hours]
        for hour, count in zip(hours, allocate(round(sum(weights)), weights)):
            hour_counts[hour] = count

    warmup = config['warmup_s']
    windows = [(None, 0, warmup, round(rate[periods[0]] * warmup / HOUR_SECONDS))]
    windows.extend((hour, warmup + hour * HOUR_SECONDS, HOUR_SECONDS, count)
                   for hour, count in enumerate(hour_counts))
    d = scenario['D']
    approach_weights = [1 + d, 1 - d, 1 + d, 1 - d]
    for hour, start, duration, count in windows:
        sequence = hour if hour is not None else 0
        yield hour, start, duration, allocate(count, approach_weights, sequence)


def build_schedule(config, scenario, *, include_vehicles=True):
    """Validate all 24 hours and the warm-up, optionally building the vehicle list."""
    periods = [period_at_hour(hour) for hour in range(24)]
    vehicles, details = [], []
    movement_weights = config['turning_profiles'][scenario['r']]
    threshold = config['headway_threshold_s']
    for hour, start, duration, approach_counts in approach_windows(config, scenario):
        sequence = hour if hour is not None else 0
        for arm_index, (arm, arm_count) in enumerate(zip(ARMS, approach_counts)):
            try:
                times = departure_times(arm_count, start, duration, scenario['B'],
                                        config['short_gap_s'], threshold)
            except InfeasibleSchedule as error:
                time = 'warm-up' if hour is None else f'{hour:02d}:00'
                raise InfeasibleSchedule(f'{arm} approach at {time}: {error}') from error
            counts = allocate(arm_count, movement_weights, sequence + arm_index)
            pairs = max(0, len(times) - 1)
            short = sum(b - a <= threshold for a, b in zip(times, times[1:]))
            if hour is not None:
                details.append({'hour': hour, 'period': periods[hour], 'approach': arm,
                                'vehicles': arm_count, **dict(zip(MOVEMENTS, counts)),
                                'target_B': scenario['B'], 'short_headways': short, 'headways': pairs,
                                'scheduled_B': short / pairs if pairs else None})
            if include_vehicles:
                routes = sorted(((i + 0.5) / n, movement)
                                for movement, n in zip(MOVEMENTS, counts) for i in range(n))
                vehicles.extend({'depart': second, 'route': f'{arm}_{movement}', 'hour': hour}
                                for second, (_, movement) in zip(times, routes))
    vehicles.sort(key=lambda car: car['depart'])
    for index, vehicle in enumerate(vehicles):
        vehicle['id'] = f'veh_{index:06d}'
    return vehicles, details


def summarize_schedule(details):
    by_period, by_arm = Counter(), {arm: Counter() for arm in ARMS}
    for row in details:
        by_period[row['period']] += row['vehicles']
        by_arm[row['approach']].update({m: row[m] for m in MOVEMENTS})
    total = sum(by_period.values())
    ns = sum(by_arm['N'].values()) + sum(by_arm['S'].values())
    scheduled_peak = by_period[PEAK] / 8
    scheduled_off = by_period[OFF_PEAK] / 5
    gaps = sum(row['headways'] for row in details)
    summary = {
        'scheduled_vehicles': total,
        'scheduled_Q': total / 24,
        'scheduled_D': (2 * ns - total) / total if total else None,
        'scheduled_P': scheduled_peak / scheduled_off if scheduled_off else None,
        'scheduled_B': sum(row['short_headways'] for row in details) / gaps if gaps else None,
    }
    for arm, movements in by_arm.items():
        arm_total = sum(movements.values())
        summary.update({f'scheduled_{arm}_{m}': movements[m] / arm_total if arm_total else None
                        for m in MOVEMENTS})
    return summary


def write_demand(config, vehicles, path, *, acceleration):
    """Use one scenario-specific acceleration for every passenger car."""
    vehicle_parameters = {**config['vehicle'], 'accel': acceleration}
    root = ET.Element('routes')
    ET.SubElement(root, 'vType', id='car', vClass='passenger', carFollowModel='Krauss',
                  **{key: str(value) for key, value in vehicle_parameters.items()})
    for arm, movements in DESTINATIONS.items():
        for movement, destination in movements.items():
            ET.SubElement(root, 'route', id=f'{arm}_{movement}',
                          edges=f'{ROAD_NAMES[arm]}_in {ROAD_NAMES[destination]}_out')
    for vehicle in vehicles:
        ET.SubElement(root, 'vehicle', id=vehicle['id'], type='car', route=vehicle['route'],
                      depart=str(vehicle['depart']), departLane='0', departPos='base',
                      departSpeed='max', arrivalPos='max')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding='utf-8', xml_declaration=True)
    return path
