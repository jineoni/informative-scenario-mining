"""Run SUMO with a common route file and save inbound-lane observations."""

from pathlib import Path
import shutil
import subprocess
import xml.etree.ElementTree as ET

from .config import DAY_SECONDS
from .network import ROAD_NAMES


def write_run_config(network_path, demand_path, config, output_dir, *, record=True):
    """Share the same timing, seed and outputs between batch and TraCI runs."""
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    edges = directory / 'inbound_edges.txt'
    edges.write_text(''.join(f'{road}_in\n' for road in ROAD_NAMES.values()))
    root = ET.Element('configuration')
    for section, options in {
        'input': {'net-file': Path(network_path).resolve(), 'route-files': Path(demand_path).resolve()},
        'time': {'begin': 0, 'end': config['warmup_s'] + DAY_SECONDS + config['drain_s'], 'step-length': 1},
        'processing': {'time-to-teleport': -1, 'max-depart-delay': -1},
        'random_number': {'seed': config['seed']},
        'output': {'tripinfo-output': 'tripinfo.xml.gz', 'tripinfo-output.write-unfinished': 'true',
                   'tripinfo-output.write-undeparted': 'true', 'fcd-output': 'fcd.xml.gz',
                   'fcd-output.filter-edges.input-file': edges.name, 'fcd-output.attributes': 'id,lane,pos,speed'},
    }.items():
        if section == 'output' and not record:
            continue
        group = ET.SubElement(root, section)
        for key, value in options.items():
            ET.SubElement(group, key, value=str(value))
    ET.indent(root)
    path = directory / 'run.sumocfg'
    ET.ElementTree(root).write(path, encoding='utf-8', xml_declaration=True)
    return path


def run_sumo(network_path, demand_path, config, output_dir, sumo='sumo'):
    executable = shutil.which(str(sumo))
    if executable is None:
        raise FileNotFoundError('Set SUMO to the installed SUMO executable.')
    path = write_run_config(network_path, demand_path, config, output_dir)
    directory = path.parent
    with (directory / 'sumo.log').open('w') as log:
        result = subprocess.run([executable, '-c', path.name, '--no-step-log', 'true'],
                                cwd=directory, stdout=log, stderr=subprocess.STDOUT)
    if result.returncode:
        raise RuntimeError(f'SUMO failed. See {directory / "sumo.log"}.')
    return directory
