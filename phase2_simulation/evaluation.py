"""Evaluate scheduled trips, stopped queues, and crossing headways near the stop line."""

from collections import defaultdict
import gzip
from pathlib import Path
import xml.etree.ElementTree as ET

from .config import DAY_SECONDS, HOUR_SECONDS, PERIODS, period_at_hour
from .network import ROAD_NAMES

ALL_DAY = 'all_day'


def xml_rows(path, tag):
    with gzip.open(path, 'rb') as source:
        iterator = ET.iterparse(source, events=('start', 'end'))
        _, root = next(iterator)
        for event, row in iterator:
            if event == 'end' and row.tag == tag:
                yield row
                root.clear()


def evaluate_trips(directory, vehicles):
    planned = {v['id']: period_at_hour(v['hour']) for v in vehicles if v['hour'] is not None}
    totals = {period: [0, 0, 0.0, 0.0] for period in (ALL_DAY, *PERIODS)}
    seen = set()
    for trip in xml_rows(directory / 'tripinfo.xml.gz', 'tripinfo'):
        vehicle = trip.get('id')
        if vehicle not in planned:
            continue
        if vehicle in seen:
            raise ValueError(f'Duplicate evaluation trip {vehicle}.')
        seen.add(vehicle)
        complete = float(trip.get('arrival', '-1')) >= 0 and trip.get('vaporized', '') in ('', '0', 'false')
        for period in (ALL_DAY, planned[vehicle]):
            counts = totals[period]
            counts[0] += 1
            if complete:
                counts[1] += 1
                counts[2] += float(trip.attrib['timeLoss'])
                counts[3] += float(trip.attrib['duration'])
    if len(seen) != len(planned):
        raise ValueError(f'TripInfo is missing {len(planned) - len(seen)} scheduled trips.')
    return {
        period: {
            'scheduled_vehicles': scheduled,
            'completed_vehicles': completed,
            'completion_rate': completed / scheduled if scheduled else None,
            'average_delay_s': delay / completed if completed else None,
            'average_travel_time_s': travel / completed if completed else None,
        }
        for period, (scheduled, completed, delay, travel) in totals.items()
    }


def evaluate_inbound(directory, network_path, config):
    start = config['warmup_s']
    end = start + DAY_SECONDS
    threshold = config['headway_threshold_s']
    lanes = {f'{road}_in_0': arm for arm, road in ROAD_NAMES.items()}
    network = ET.parse(network_path)
    lines = {lane.attrib['id']: float(lane.attrib['length']) - config['observation_distance_m']
             for lane in network.iter('lane') if lane.get('id') in lanes}
    if set(lines) != set(lanes) or min(lines.values()) <= 0:
        raise ValueError('Every inbound lane must contain the 50 m measurement line.')
    # The default buffer catches queues near the observation line. A stopped vehicle
    # remains tracked until it passes the buffer, including discharge after green.
    buffer_m = config['queue_line_buffer_m']
    halted = config['halt_speed_mps']
    queued = {lane: set() for lane in lanes}
    exposed_since_crossing = dict.fromkeys(lanes, False)
    last_crossing = {}
    previous_positions = {}
    counts = defaultdict(lambda: [0, 0, 0, 0])
    queue = defaultdict(int)
    seconds = defaultdict(int)
    expected_second = 0
    for step in xml_rows(directory / 'fcd.xml.gz', 'timestep'):
        second = float(step.attrib['time'])
        if second != expected_second:
            raise ValueError(f'Missing or duplicate FCD timestep at {expected_second} s.')
        expected_second += 1
        if second > end:
            break
        current_positions = {}
        crossings = defaultdict(list)
        stopped = 0
        for car in step:
            lane = car.get('lane')
            if lane not in lanes:
                continue
            vehicle, position, speed = car.attrib['id'], float(car.attrib['pos']), float(car.attrib['speed'])
            key = (lane, vehicle)
            current_positions[key] = position
            if speed < halted:
                stopped += 1
                if position <= lines[lane] + buffer_m:
                    queued[lane].add(vehicle)
            before = previous_positions.get(key)
            if before is not None and before < lines[lane] <= position:
                crossing_time = second - 1 + (lines[lane] - before) / (position - before)
                crossings[lane].append(crossing_time)
        if start <= second < end:
            period = period_at_hour(int(second - start) // HOUR_SECONDS)
            for group in (ALL_DAY, period):
                queue[group] += stopped
                seconds[group] += 1
        for lane, arm in lanes.items():
            active = bool(queued[lane])
            exposed_since_crossing[lane] |= active
            for when in sorted(crossings[lane]):
                if not start <= when < end:
                    continue
                period = period_at_hour(int(when - start) // HOUR_SECONDS)
                previous = last_crossing.get(lane)
                if previous is not None:
                    last_time, last_period, prior_exposure = previous
                    short = when - last_time <= threshold
                    exposed = prior_exposure or exposed_since_crossing[lane]
                    groups = (ALL_DAY, period) if last_period == period else (ALL_DAY,)
                    for group in groups:
                        row = counts[group, arm]
                        row[0] += 1
                        row[1] += short
                        row[2] += not exposed
                        row[3] += short and not exposed
                last_crossing[lane] = (when, period, active)
                exposed_since_crossing[lane] = active
            queued[lane] = {vehicle for vehicle in queued[lane]
                            if current_positions.get((lane, vehicle), float('inf')) <= lines[lane] + buffer_m}
        previous_positions = current_positions
    if seconds[ALL_DAY] != DAY_SECONDS or expected_second <= end:
        raise ValueError('FCD data does not cover the full evaluation day and final crossing step.')

    def share_metrics(values):
        pairs, short, unflagged, unflagged_short = values
        return {'headways_50m': pairs, 'short_headways_50m': short,
                'B_50m': short / pairs if pairs else None,
                'unflagged_headways_50m': unflagged, 'unflagged_short_headways_50m': unflagged_short,
                'B_50m_unflagged': unflagged_short / unflagged if unflagged else None}

    metrics, approaches = {}, []
    for period in (ALL_DAY, *PERIODS):
        arm_counts = [counts[period, arm] for arm in lanes.values()]
        metrics[period] = {'average_queue_vehicles': queue[period] / seconds[period],
                           **share_metrics(map(sum, zip(*arm_counts)))}
        for arm in lanes.values():
            approaches.append({'period': period, 'approach': arm, **share_metrics(counts[period, arm])})
    return metrics, approaches


def evaluate_run(directory, network_path, vehicles, config):
    directory = Path(directory)
    trips = evaluate_trips(directory, vehicles)
    inbound, approaches = evaluate_inbound(directory, network_path, config)
    return [{'period': period, **trips[period], **inbound[period]} for period in trips], approaches
