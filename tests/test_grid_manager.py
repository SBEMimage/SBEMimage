# -*- coding: utf-8 -*-

# ==============================================================================
#   This source file is part of SBEMimage (github.com/SBEMimage)
#   (c) 2018-2020 Friedrich Miescher Institute for Biomedical Research, Basel,
#   and the SBEMimage developers.
#   This software is licensed under the terms of the MIT License.
#   See LICENSE.txt in the project root folder.
# ==============================================================================

"""Tests for GridManager.py"""

import pytest

# Use the default configuration for all tests
from test_load_config import config, sysconfig

from GridManager import GridManager
from sem.SEM import SEM
from CoordinateSystem import CoordinateSystem

@pytest.fixture
def grid_manager():
    # Create CoordinateSystem instance
    cs = CoordinateSystem(config, sysconfig)
    # Create SEM (base class) instance
    sem = SEM(config, sysconfig)
    # Create and return GridManager instance
    return GridManager(config, sem, cs)

def test_initial_config(grid_manager):
    assert grid_manager.number_grids == 1

def test_create_new_grids(grid_manager):
    grid_manager.add_new_grid()
    grid_manager.add_new_grid()
    assert grid_manager.number_grids == 3
    grid_manager.delete_grid()
    assert grid_manager.number_grids == 2

def test_manipulate_grids(grid_manager):
    grid_manager[0].size = 10, 10
    assert grid_manager[0].size == [10, 10]
    grid_manager[0].deactivate_all_tiles()
    assert grid_manager[0].number_active_tiles() == 0
    grid_manager[0].activate_all_tiles()
    assert grid_manager[0].number_active_tiles() == 100


@pytest.mark.parametrize('stage_calibration', [
    [1, 1, 0, 0], [1.05, 0.97, 0.02, 0.03], [-1, 1, 0, 0]])
def test_grid_from_overview_roi_covers_roi(grid_manager, stage_calibration):
    grid_manager.cs.stage_calibration = stage_calibration
    grid_manager.cs.apply_stage_calibration()
    ref_center = [500, 300]
    # The second region updates the grid added for the first one
    for roi_center, size in (([100, 50], [400, 200]), ([-60, 80], [150, 300])):
        grid_manager.add_new_grid_from_overview_roi(None, 7, roi_center, size, ref_center)
        assert grid_manager.number_grids == 2
        grid = grid_manager[1]
        assert grid.centre_dx_dy == pytest.approx([ref_center[0] + roi_center[0], ref_center[1] + roi_center[1]])
        assert list(grid.sw_sh) == size
        assert grid.size == grid_manager.calc_tiles_from_roi(grid, size)
