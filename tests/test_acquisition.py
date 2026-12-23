"""Tests for Acquisition.py"""

import json
import pytest
from unittest.mock import MagicMock

from Acquisition import Acquisition
from Autofocus import Autofocus
from constants import Error
from CoordinateSystem import CoordinateSystem
from GridManager import GridManager
from ImageInspector import ImageInspector
from microtome.Microtome_Mock import Microtome_Mock
from OverviewManager import OverviewManager
from sem.SEM import SEM
from sem.SEM_Mock import SEM_Mock
from Stage import Stage
from test_utils import init_log, init_read_configs


@pytest.fixture
def acq():
    """Acquisition with three grids of 2 x 2 active tiles; devices and tile acquisition are stubbed."""
    init_log()
    config, sysconfig = init_read_configs('mock.ini', 'mock.cfg')
    cs = CoordinateSystem(config, sysconfig)
    gm = GridManager(config, SEM(config, sysconfig), cs)
    while gm.number_grids < 3:
        gm.add_new_grid()
    for grid in gm:
        grid.size = [2, 2]
        grid.active = True
        grid.acq_interval, grid.acq_interval_offset = 1, 0
        grid.activate_all_tiles()

    sem = MagicMock(additional_cycle_time=0, DEFAULT_DELAY=0)
    autofocus = MagicMock(method=0, tracking_mode=1, afss_active=False)
    autofocus.current_slice_active.return_value = (True, True)
    acquisition = Acquisition(config, sysconfig, sem, MagicMock(), MagicMock(), MagicMock(), gm, cs,
                              MagicMock(), autofocus, MagicMock(), MagicMock(), MagicMock())
    acquisition.reset_acquisition()
    acquisition.use_autofocus = True
    acquisition.tile_grab_durations = []
    acquisition.tile_inspect_durations = []
    acquisition.tile_mirror_durations = []
    acquisition.afss_handle_series = MagicMock()
    acquisition.do_autofocus_before_grid_acq = MagicMock()
    acquisition.imaged = []

    def acquire_tile(grid_index, tile_index, *args, **kwargs):
        acquisition.imaged.append((grid_index, tile_index))
        acquisition.tiles_acquired.append(tile_index)
        return None, '', '', True, True, False, False

    acquisition.acquire_tile = acquire_tile
    return acquisition


def tiles_of(acq, *grid_indices):
    return [(grid_index, tile_index) for grid_index in grid_indices for tile_index in acq.gm[grid_index].active_tiles]


def autofocused_grids(acq):
    return [call.args[0] for call in acq.do_autofocus_before_grid_acq.call_args_list]


def test_grid_without_active_tiles_is_skipped(acq):
    acq.gm[1].deactivate_all_tiles()
    acq.acquire_all_grids()
    assert acq.imaged == tiles_of(acq, 0, 2)
    assert autofocused_grids(acq) == [0, 2]


def test_resume_after_interrupted_grid_was_emptied(acq):
    acq.grids_acquired = [0]
    acq.tiles_acquired = [0, 1]
    acq.acq_interrupted = True
    acq.acq_interrupted_at = [1, 2]
    acq.gm[1].deactivate_all_tiles()
    acq.acquire_all_grids()
    assert acq.imaged == tiles_of(acq, 2)
    assert autofocused_grids(acq) == [2]
    assert not acq.acq_interrupted
    assert acq.tiles_acquired == []
    assert acq.grids_acquired == []


@pytest.mark.parametrize('pause_state, error_state', [(1, Error.none), (None, Error.grab_image)])
def test_no_grid_acquired_when_paused_or_in_error(acq, pause_state, error_state):
    acq.pause_state = pause_state
    acq.error_state = error_state
    acq.acquire_all_grids()
    assert acq.imaged == []
    assert autofocused_grids(acq) == []


@pytest.mark.parametrize('array_mode', [False, True])
@pytest.mark.parametrize('pause_state', [None, 2])
def test_autofocus_error_before_grid_pauses_immediately(acq, monkeypatch, array_mode, pause_state):
    def fail_autofocus(*args):
        acq.error_state = Error.autofocus_smartsem

    del acq.do_autofocus_before_grid_acq    # use the real method
    acq.do_autofocus = fail_autofocus
    acq.do_autofocus_position = fail_autofocus
    acq.autofocus.autostig_delay = 1
    monkeypatch.setattr(GridManager, 'array_mode', array_mode)
    acq.gm.array_autofocus_points = MagicMock(return_value=[(0, 0)])
    acq.gm[0].active_tiles = [0, 1]
    acq.gm[0][3].autofocus_active = True
    if pause_state:
        acq.pause_acquisition(pause_state)
    acq.acquire_all_grids()
    assert acq.imaged == []
    assert acq.pause_state == 1
    assert acq.error_state == Error.autofocus_smartsem
    assert acq.acq_interrupted and acq.acq_interrupted_at[0] == 0


class MockRun:
    """Complete acquisition loop on the mock SEM and microtome, recording what the devices are told to do."""

    def __init__(self, base_dir, array_mode=False):
        init_log()
        config, sysconfig = init_read_configs('mock.ini', 'mock.cfg')
        config['acq'].update({'base_dir': str(base_dir), 'mock_type': 'uniform', 'number_slices': '2',
                              'take_overviews': 'False', 'use_autofocus': 'True'})
        config['autofocus'].update({'method': '0', 'tracking_mode': '1', 'interval': '1', 'autostig_delay': '0',
                                    'ref_tiles': '[]'})
        sem = SEM_Mock(config, sysconfig)
        microtome = Microtome_Mock(config, sysconfig)
        self.stage = Stage(sem, microtome)
        cs = CoordinateSystem(config, sysconfig)
        sem.cs = cs
        self.gm = GridManager(config, sem, cs)
        ovm = OverviewManager(config, sem, cs)
        while self.gm.number_grids < 3:
            self.gm.add_new_grid()
        for grid_index, grid in enumerate(self.gm):
            grid.size = [2, 2]
            grid.frame_size_selector = 0
            grid.active = True
            grid.origin_sx_sy = [1000 * grid_index, 0]
            grid.active_tiles = [0, 1, 2]
            grid[3].autofocus_active = True
        if array_mode:
            # Each grid is a section, with tile 3 as its autofocus point
            self.gm.array_data.active = True
            for grid in self.gm:
                grid.array_autofocus_points_source = [grid[3].sx_sy - grid.centre_sx_sy]
        self.sem = sem
        self.acq = Acquisition(config, sysconfig, sem, microtome, self.stage, ovm, self.gm, cs,
                               ImageInspector(config, ovm, self.gm), Autofocus(config, sem, self.gm),
                               MagicMock(), MagicMock(), MagicMock())
        self.moves, self.autofocused, self.imaged, self.cuts = [], [], [], []
        self.on_autofocus = lambda: True
        move_stage, acquire_frame = microtome.move_stage_to_xy, sem.acquire_frame

        def record_move(coordinates):
            self.moves.append(self.tile_at(coordinates))
            return move_stage(coordinates)

        def record_autofocus(*args):
            self.autofocused.append((self.acq.slice_counter, *self.tile_at(self.stage.get_xy())))
            return self.on_autofocus()

        def record_frame(*args, **kwargs):
            self.imaged.append((self.acq.slice_counter, *self.tile_at(self.stage.get_xy())))
            return acquire_frame(*args, **kwargs)

        microtome.move_stage_to_xy = record_move
        microtome.do_full_cut = lambda: self.cuts.append(self.acq.slice_counter)
        sem.run_autofocus_stig = record_autofocus
        sem.run_autofocus = record_autofocus
        sem.acquire_frame = record_frame

    def tile_at(self, coordinates):
        """Return (grid_index, tile_index) of the tile at the given stage coordinates."""
        return next((grid_index, tile_index) for grid_index, grid in enumerate(self.gm)
                    for tile_index in range(grid.number_tiles)
                    if tuple(grid[tile_index].sx_sy) == pytest.approx(tuple(coordinates)))

    def expected_tiles(self, slice_counter, *grid_indices):
        return [(slice_counter, *tile) for tile in tiles_of(self.acq, *grid_indices)]


@pytest.fixture
def no_delays(monkeypatch):
    for module in ('Acquisition', 'Autofocus', 'sem.SEM_Mock'):
        monkeypatch.setattr(f'{module}.sleep', lambda seconds: None)


@pytest.fixture
def mock_run(tmp_path, qapp, no_delays):
    return MockRun(tmp_path)


def test_mock_run_leaves_empty_grid_alone(mock_run, tmp_path):
    mock_run.gm[1].deactivate_all_tiles()
    mock_run.acq.run_acquisition()
    assert mock_run.acq.error_state == Error.none
    assert mock_run.acq.stack_completed
    assert mock_run.imaged == mock_run.expected_tiles(0, 0, 2) + mock_run.expected_tiles(1, 0, 2)
    assert mock_run.autofocused == [(1, 0, 3), (1, 2, 3)]
    assert 1 not in {grid_index for grid_index, _ in mock_run.moves}
    logs = ''.join(path.read_text() for path in tmp_path.rglob('*.txt'))
    assert logs.count('has no active tiles, skipped') == 2


def test_mock_run_autofocus_error_with_pause_pending(mock_run):
    def pause_after_slice_and_fail():
        mock_run.acq.pause_acquisition(2)
        return False

    mock_run.on_autofocus = pause_after_slice_and_fail
    mock_run.acq.run_acquisition()
    first_slice = mock_run.expected_tiles(0, 0, 1, 2)
    assert mock_run.acq.error_state == Error.autofocus_smartsem
    assert mock_run.imaged == first_slice
    assert mock_run.moves[-1] == (0, 3)     # no stage move after the failed autofocus
    assert mock_run.acq.acq_interrupted_at == [0, 3]
    assert mock_run.cuts == [0]

    # Resuming acquires the interrupted slice completely, without gaps or duplicates
    mock_run.on_autofocus = lambda: True
    mock_run.acq.run_acquisition()
    assert mock_run.acq.error_state == Error.none
    assert mock_run.acq.stack_completed
    assert mock_run.imaged == first_slice + mock_run.expected_tiles(1, 0, 1, 2)
    assert mock_run.cuts == [0, 1]


@pytest.fixture
def array_run(tmp_path, qapp, no_delays):
    run = MockRun(tmp_path, array_mode=True)
    run.acq.number_slices = 0
    run.acq.autofocus.autostig_delay = 2
    return run


@pytest.mark.parametrize('focus_tiles', [[3], [3, 0], [3, 0, 1], [3, 0, 1, 2]])
def test_mock_run_array_autofocus(array_run, focus_tiles):
    for grid in array_run.gm:
        grid.array_autofocus_points_source = [grid[tile_index].sx_sy - grid.centre_sx_sy for tile_index in focus_tiles]

    def focus():
        array_run.sem.set_wd(0.006)
        return True

    array_run.on_autofocus = focus
    array_run.acq.run_acquisition()
    assert array_run.acq.error_state == Error.none
    # On every second section, the first point also gets autostig, with autofocus before and after it
    assert array_run.autofocused == [(0, grid_index, tile_index) for grid_index in range(3)
                                     for tile_index in ([3] if grid_index % 2 == 0 else []) + focus_tiles]
    assert array_run.imaged == array_run.expected_tiles(0, 0, 1, 2)
    assert [tile.wd for grid in array_run.gm for tile in grid] == pytest.approx([0.006] * 12)


@pytest.mark.parametrize('method', [0, 3])
def test_mock_run_array_autofocus_error_pauses(array_run, method):
    array_run.acq.autofocus.method = method     # 0: SEM autofocus fails, 3: MAPFoSt is not supported
    array_run.on_autofocus = lambda: False
    array_run.acq.run_acquisition()
    assert array_run.acq.error_state == Error.autofocus_smartsem
    assert array_run.acq.pause_state == 1
    assert array_run.moves == [(0, 3)]
    assert array_run.imaged == []


@pytest.mark.parametrize('failure', [
    ConnectionRefusedError(), ConnectionResetError(), json.JSONDecodeError('Expecting value', '', 0),
    [], {'commands': [{'args': []}]}, {'commands': [{'msg': 'SET OV INTERVAL', 'args': [99, 1]}]}])
def test_mock_run_tcp_error_pauses_before_slice(mock_run, failure):
    acq = mock_run.acq
    acq.use_tcp = True
    acq.tcp_remote.send.side_effect = [{'commands': []}, failure]
    acq.run_acquisition()
    first_slice = mock_run.expected_tiles(0, 0, 1, 2)
    assert acq.error_state == Error.tcp_remote
    assert acq.pause_state == 1
    assert not acq.stack_completed
    assert mock_run.imaged == first_slice
    assert mock_run.autofocused == []
    assert mock_run.cuts == [0]
    acq.main_controls_trigger.transmit.assert_any_call('ERROR PAUSE')

    # Resuming repeats the exchange and acquires the slice
    acq.tcp_remote.send.side_effect = [{'commands': []}]
    acq.run_acquisition()
    assert acq.error_state == Error.none
    assert acq.stack_completed
    assert mock_run.imaged == first_slice + mock_run.expected_tiles(1, 0, 1, 2)
    assert mock_run.cuts == [0, 1]


def test_mock_run_tcp_commands(mock_run):
    acq = mock_run.acq
    acq.use_tcp = True
    acq.tcp_remote.send.side_effect = [
        {'commands': [{'msg': 'NOT A COMMAND'}, {'msg': 'SET SLICE THICKNESS', 'args': [40]}]},
        {'commands': [{'msg': 'PAUSE', 'kwargs': {'pause_state': 1}}]}]
    acq.run_acquisition()
    assert acq.error_state == Error.none
    assert acq.slice_thickness == 40
    assert acq.pause_state == 1
    assert mock_run.imaged == mock_run.expected_tiles(0, 0, 1, 2)
    assert mock_run.cuts == [0]
