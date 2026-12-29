"""PPO/SUMO bridge, disjoint scenario sets, and validation-based checkpoint selection."""

from copy import deepcopy
from itertools import combinations
import json
from pathlib import Path
import random
import shutil
import subprocess
from functools import lru_cache
from uuid import uuid4

import gymnasium as gym
import numpy as np
from gymnasium import spaces
from stable_baselines3 import PPO
from stable_baselines3.common.callbacks import BaseCallback
import traci
from traci import constants as tc

from .config import DAY_SECONDS, scenario_grid
from .controller import write_controller
from .demand import InfeasibleSchedule, build_schedule, write_demand
from .network import ARMS, ROAD_NAMES, build_network
from .runner import write_run_config


@lru_cache(maxsize=1)
def in_process_sumo(executable):
    """Use the same engine version when replacing the TraCI socket connection."""
    import libsumo
    binary_version = subprocess.check_output([executable, '--version'], text=True).splitlines()[0].split()[-1]
    library_version = libsumo.getVersion()[1].split()[-1]
    if binary_version != library_version:
        raise RuntimeError(f'SUMO {binary_version} and libsumo {library_version} must match.')
    return libsumo


def scenario_key(config, scenario):
    """Identity includes actual turning percentages, not just a profile name."""
    return (scenario['Q'], scenario['D'], tuple(config['turning_profiles'][scenario['r']]),
            scenario['P'], scenario['B'], scenario['A'])


def prepare_scenario_splits(config, output_dir):
    """Keep the predefined grid as test; sample feasible intermediate train/validation inputs."""
    rng = random.Random(config['rl']['split_seed'])
    acceleration_levels = config['acceleration_mps2']
    splits = {'train': [], 'validation': [], 'test': scenario_grid(config)}
    used = {scenario_key(config, row) for row in splits['test']}
    for split, count in [('train', config['rl']['train_scenarios']),
                         ('validation', config['rl']['validation_scenarios'])]:
        for attempt in range(count * 1000):
            row = {'scenario_id': f'{split}_{len(splits[split]) + 1:03d}',
                   'Q': rng.randint(min(config['demand_vph']), max(config['demand_vph'])),
                   'D': round(rng.uniform(min(config['directional_imbalance']),
                                          max(config['directional_imbalance'])), 4),
                   'r': rng.choice(list(config['turning_profiles'])),
                   'P': round(rng.uniform(min(config['peak_to_off_peak']),
                                          max(config['peak_to_off_peak'])), 4),
                   'B': round(rng.uniform(min(config['platooning']), max(config['platooning'])), 4),
                   # Cycle levels so both train and validation cover acceleration.
                   'A': acceleration_levels[len(splits[split]) % len(acceleration_levels)]}
            key = scenario_key(config, row)
            if key in used:
                continue
            try:
                build_schedule(config, row, include_vehicles=False)
            except InfeasibleSchedule:
                continue
            used.add(key)
            splits[split].append(row)
            if len(splits[split]) == count:
                break
        if len(splits[split]) != count:
            raise ValueError(f'Could not sample {count} feasible {split} scenarios.')
    keys = {name: {scenario_key(config, row) for row in rows} for name, rows in splits.items()}
    assert all(not keys[a] & keys[b] for a, b in combinations(keys, 2))
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    manifest = {'seed': config['rl']['split_seed'], 'config': deepcopy(config), 'splits': splits}
    path = directory / 'scenario_splits.json'
    if path.exists() and json.loads(path.read_text()) != manifest:
        raise ValueError('Scenario split manifest differs. Use a new output directory for this experiment.')
    path.write_text(json.dumps(manifest, indent=2) + '\n')
    return splits


class TrafficSignalEnv(gym.Env):
    """One decision sets one green duration; the approach order never changes.

    Observation: N/E/S/W vehicle counts, N/E/S/W stopped counts, four-element
    one-hot current green approach. Reward: negative stopped vehicle-seconds on
    inbound edges during green, yellow and all-red. No completion-rate metric.
    """

    metadata = {'render_modes': []}

    def __init__(self, config, network_path, scenarios, work_dir, *, sumo='sumo',
                 route_file=None, record=False, backend='traci'):
        super().__init__()
        self.config = config
        self.network_path = Path(network_path).resolve()
        self.scenarios = list(scenarios)
        if not self.scenarios:
            raise ValueError('Provide at least one scenario.')
        self.work_dir = Path(work_dir).resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.sumo = shutil.which(str(sumo))
        if not self.sumo:
            raise FileNotFoundError('Set SUMO to the installed SUMO executable.')
        self.route_file = Path(route_file).resolve() if route_file else None
        self.record = record
        if backend not in ('traci', 'libsumo'):
            raise ValueError('backend must be traci or libsumo.')
        self.backend = backend
        self.durations = config['rl']['green_durations_s']
        self.action_space = spaces.Discrete(len(self.durations))
        self.observation_space = spaces.Box(0, np.inf, shape=(12,), dtype=np.float32)
        self.connection = None
        self.log = None
        self.arm_index = 0
        self.done = False
        self._scenario_order = []
        self.end_time = config['warmup_s'] + DAY_SECONDS + config['drain_s']

    def _observation(self):
        vehicles, stopped = [], []
        for arm in ARMS:
            edge = f'{ROAD_NAMES[arm]}_in'
            values = self.connection.edge.getSubscriptionResults(edge)
            vehicles.append(values[tc.LAST_STEP_VEHICLE_NUMBER])
            if self.config['halt_speed_mps'] == 0.1:
                # SUMO's halting count uses the same speed < 0.1 m/s criterion.
                stopped.append(values[tc.LAST_STEP_VEHICLE_HALTING_NUMBER])
            else:
                ids = self.connection.edge.getLastStepVehicleIDs(edge)
                stopped.append(sum(self.connection.vehicle.getSpeed(v) < self.config['halt_speed_mps']
                                   for v in ids))
        phase = [int(i == self.arm_index) for i in range(len(ARMS))]
        return np.asarray([*vehicles, *stopped, *phase], dtype=np.float32)

    def _phase(self, index, duration):
        # Explicitly set every transition; a long duration prevents autonomous switches.
        self.connection.trafficlight.setPhase('center', index)
        self.connection.trafficlight.setPhaseDuration('center', duration + 1)

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        self.close()
        self.done = False
        self.arm_index = 0
        index = (options or {}).get('scenario_index')
        if index is None:
            # Visit the whole fixed training set before starting another shuffled pass.
            if seed is not None:
                self._scenario_order = []
            if not self._scenario_order:
                self._scenario_order = self.np_random.permutation(len(self.scenarios)).tolist()
            index = self._scenario_order.pop()
        scenario = self.scenarios[index]
        if self.route_file is None:
            vehicles, _ = build_schedule(self.config, scenario)
            routes = write_demand(self.config, vehicles, self.work_dir / 'demand.rou.xml',
                                  acceleration=scenario['A'])
        else:
            routes = self.route_file
        path = write_run_config(self.network_path, routes, self.config, self.work_dir,
                                record=self.record)
        label = f'phase3_{uuid4().hex}'
        try:
            command = [self.sumo, '-c', str(path), '--no-step-log', 'true']
            if self.backend == 'libsumo':
                engine = in_process_sumo(self.sumo)
                engine.start([*command, '--log', str(self.work_dir / 'sumo.log')])
                self.connection = engine
            else:
                self.log = (self.work_dir / 'sumo.log').open('w')
                traci.start(command, label=label, stdout=self.log, doSwitch=False)
                self.connection = traci.getConnection(label)
            for arm in ARMS:
                self.connection.edge.subscribe(f'{ROAD_NAMES[arm]}_in',
                                               (tc.LAST_STEP_VEHICLE_NUMBER,
                                                tc.LAST_STEP_VEHICLE_HALTING_NUMBER))
            # Use the same fixed-time program during warm-up. If it ends mid-phase,
            # finish that phase's clearance before the first learned green decision.
            warmup = self.config['warmup_s']
            while self.connection.simulation.getTime() < warmup:
                self.connection.simulationStep()
            phase = self.connection.trafficlight.getPhase('center')
            remaining = (self.connection.trafficlight.getNextSwitch('center')
                         - self.connection.simulation.getTime())
            queue_sum, seconds = 0.0, 0
            if phase % 3 or abs(remaining - self.config['fixed_green_s']) > 1e-6:
                while True:
                    self.connection.simulationStep()
                    second = self.connection.simulation.getTime() - 1
                    if warmup <= second < warmup + DAY_SECONDS:
                        queue_sum += float(self._observation()[4:8].sum())
                        seconds += 1
                    next_phase = self.connection.trafficlight.getPhase('center')
                    if next_phase != phase and next_phase % 3 == 0:
                        phase = next_phase
                        break
            self.arm_index = phase // 3
            self._phase(phase, max(self.durations))
            return self._observation(), {'scenario_id': scenario['scenario_id'],
                                         'queue_sum': queue_sum, 'queue_seconds': seconds}
        except BaseException:
            self.close()
            raise

    def _cycle(self, green, *, stop_at):
        reward = 0.0
        queue_sum = 0.0
        queue_seconds = 0
        elapsed = 0
        start_eval = self.config['warmup_s']
        end_eval = start_eval + DAY_SECONDS
        now = self.connection.simulation.getTime()
        for offset, duration in [(0, green), (1, self.config['yellow_s']),
                                 (2, self.config['all_red_s'])]:
            if now >= stop_at:
                break
            self._phase(self.arm_index * 3 + offset, duration)
            for _ in range(duration):
                if now >= stop_at:
                    break
                self.connection.simulationStep()
                second = now
                now += 1  # The shared SUMO configuration fixes the step length at 1 s.
                stopped = float(self._observation()[4:8].sum())
                reward -= stopped  # 1 s step, so this is vehicle-seconds.
                elapsed += 1
                # Match the offline evaluation's [warm-up, warm-up + 24 h) samples.
                if start_eval <= second < end_eval:
                    queue_sum += stopped
                    queue_seconds += 1
        self.arm_index = (self.arm_index + 1) % len(ARMS)
        return reward, queue_sum, queue_seconds, elapsed

    def step(self, action):
        if self.connection is None or self.done:
            raise RuntimeError('Call reset before stepping a new episode.')
        if not self.action_space.contains(action):
            raise ValueError(f'Invalid green-duration action: {action}')
        reward, queue_sum, seconds, elapsed = self._cycle(self.durations[int(action)], stop_at=self.end_time)
        self.done = self.connection.simulation.getTime() >= self.end_time
        # Expose the approach whose green duration is being selected next.
        if not self.done:
            self._phase(self.arm_index * 3, max(self.durations))
        return self._observation(), reward, False, self.done, {
            'queue_sum': queue_sum, 'queue_seconds': seconds, 'elapsed_s': elapsed,
        }

    def close(self):
        if self.connection is not None:
            try:
                self.connection.close()
            finally:
                self.connection = None
        if self.log is not None:
            self.log.close()
            self.log = None


def validate_policy(model, config, network_path, scenarios, work_dir, *, sumo='sumo'):
    """No learning: average the time-mean inbound queue equally across validation scenarios."""
    env = TrafficSignalEnv(config, network_path, scenarios, work_dir, sumo=sumo)
    scores = []
    try:
        for index, scenario in enumerate(scenarios):
            obs, initial = env.reset(options={'scenario_index': index})
            done = False
            queue_sum, seconds = initial['queue_sum'], initial['queue_seconds']
            while not done:
                action, _ = model.predict(obs, deterministic=True)
                obs, _, terminated, truncated, info = env.step(int(action))
                done = terminated or truncated
                queue_sum += info['queue_sum']
                seconds += info['queue_seconds']
            if seconds != DAY_SECONDS:
                raise ValueError('Validation must cover the entire evaluation period.')
            scores.append(queue_sum / seconds)
    finally:
        env.close()
    return float(np.mean(scores))


class ValidationCheckpoints(BaseCallback):
    def __init__(self, config, network, validation, directory, *, sumo='sumo', progress=None):
        super().__init__()
        self.config, self.network, self.validation = config, network, validation
        self.directory, self.sumo, self.progress = Path(directory), sumo, progress
        self.interval = config['rl']['checkpoint_timesteps']
        self.last_step = 0
        self.best_score = float('inf')
        self.history = []

    def _on_step(self):
        # Checkpoints are evaluated after PPO updates, at rollout boundaries.
        return True

    def _checkpoint(self):
        steps = self.num_timesteps
        if steps == self.last_step:
            return
        path = self.directory / f'checkpoint_{steps:08d}'
        self.model.save(path)
        score = validate_policy(self.model, self.config, self.network, self.validation,
                                self.directory / 'validation', sumo=self.sumo)
        if score < self.best_score:
            self.best_score = score
            self.model.save(self.directory / 'best_model')
        self.last_step = steps
        row = {'timesteps': steps, 'validation_mean_queue_vehicles': score,
               'checkpoint': str(path.with_suffix('.zip'))}
        self.history.append(row)
        (self.directory / 'validation_history.json').write_text(json.dumps(self.history, indent=2) + '\n')
        if self.progress:
            self.progress(row)

    def _on_rollout_start(self):
        if self.num_timesteps - self.last_step >= self.interval:
            self._checkpoint()

    def _on_training_end(self):
        self._checkpoint()


def train_policy(config, splits, output_dir, *, sumo='sumo', netconvert='netconvert', progress=None):
    """Train PPO only on train; choose a frozen checkpoint only using validation queue."""
    keys = {name: {scenario_key(config, row) for row in rows} for name, rows in splits.items()}
    if set(keys) != {'train', 'validation', 'test'} or any(keys[a] & keys[b] for a, b in combinations(keys, 2)):
        raise ValueError('Provide disjoint train, validation, and test scenario combinations.')
    if not all(keys.values()):
        raise ValueError('All three scenario sets must be nonempty.')
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    network = write_controller(build_network(config, directory / 'network', netconvert), config, 'rl')
    env = TrafficSignalEnv(config, network, splits['train'], directory / 'train', sumo=sumo)
    callback = ValidationCheckpoints(config, network, splits['validation'], directory,
                                     sumo=sumo, progress=progress)
    settings = config['rl']
    try:
        model = PPO('MlpPolicy', env, seed=settings['split_seed'],
                    learning_rate=settings['learning_rate'], n_steps=settings['n_steps'],
                    batch_size=settings['batch_size'], n_epochs=settings['n_epochs'], verbose=0)
        model.learn(total_timesteps=settings['total_timesteps'], callback=callback)
    finally:
        env.close()
    return directory / 'best_model.zip'


def run_rl_policy(network_path, demand_path, config, output_dir, scenario, policy, *,
                  sumo='sumo', backend='libsumo'):
    """Run a frozen policy against the exact route file used by the other controllers."""
    model = PPO.load(policy, device='cpu') if isinstance(policy, (str, Path)) else policy
    env = TrafficSignalEnv(config, network_path, [scenario], output_dir, sumo=sumo,
                           route_file=demand_path, record=True, backend=backend)
    try:
        obs, _ = env.reset(options={'scenario_index': 0})
        done = False
        while not done:
            action, _ = model.predict(obs, deterministic=True)
            obs, _, terminated, truncated, _ = env.step(int(action))
            done = terminated or truncated
    finally:
        env.close()
    return Path(output_dir).resolve()
