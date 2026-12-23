# -*- coding: utf-8 -*-

# ==============================================================================
#   This source file is part of SBEMimage (github.com/SBEMimage)
#   (c) 2018-2022 Friedrich Miescher Institute for Biomedical Research, Basel,
#   and the SBEMimage developers.
#   This software is licensed under the terms of the MIT License.
#   See LICENSE.txt in the project root folder.
# ==============================================================================

"""This module controls the acquisition process for SBEM stacks or wafers.

The instance self.acq from class Acquisition is created in MainControls.py. Its
method run(), which contains the acquisition loop, is started in a thread from
MainControls.py.
"""
import copy
import os
import shutil
import datetime
import json
import math

import numpy as np
from statistics import mean
from time import sleep, time
from dateutil.relativedelta import relativedelta
from qtpy.QtWidgets import QMessageBox

from constants import Error, Errors, FOCUS, STIG_X, STIG_Y, AFSS_LABELS, DEFAULT_PYRAMID_LEVELS
import constants
import utils
import utils_afss

from image_io import imwrite, imread


class Acquisition:

    def __init__(self, config, sysconfig, sem, microtome, stage,
                 overview_manager, grid_manager, coordinate_system,
                 image_inspector, autofocus, notifications, 
                 tcp_remote, main_controls_trigger):
        self.cfg = config
        self.syscfg = sysconfig
        self.sem = sem
        self.microtome = microtome
        self.stage = stage
        self.ovm = overview_manager
        self.gm = grid_manager
        self.cs = coordinate_system
        self.img_inspector = image_inspector
        self.autofocus = autofocus
        self.notifications = notifications
        self.tcp_remote = tcp_remote
        self.main_controls_trigger = main_controls_trigger

        # Error state (see full list: utils.Errors) and further info
        # about the error in a string
        self.error_state = Error.none
        self.error_info = ''

        # Log file handles
        self.main_log_file = None
        self.imagelist_file = None
        self.imagelist_ov_file = None
        self.mirror_imagelist_file = None
        self.mirror_imagelist_ov_file = None
        self.incident_log_file = None
        self.metadata_file = None
        # Filename of current Viewport screenshot
        self.vp_screenshot_filename = None

        # Remove trailing slashes and whitespace from base directory string
        self.cfg['acq']['base_dir'] = self.cfg['acq']['base_dir'].rstrip(r'\\\/ ')
        self.base_dir = self.cfg['acq']['base_dir']
        # pause_state:
        # 1 -> pause immediately, 2 -> pause after completing current slice
        self.pause_state = None
        self.acq_paused = (self.cfg['acq']['paused'].lower() == 'true')
        self.stack_completed = False
        self.report_requested = False
        self.slice_counter = int(self.cfg['acq']['slice_counter'])
        if microtome is None:
            self.number_slices = 0
        else:
            self.number_slices = int(self.cfg['acq']['number_slices'])
        self.slice_thickness = int(self.cfg['acq']['slice_thickness'])
        # use_target_z_diff: Whether to use a target depth (true), or a target number of slices (false)
        self.use_target_z_diff = (
                self.cfg['acq']['use_target_z_diff'].lower() == 'true')
        self.target_z_diff = float(self.cfg['acq']['target_z_diff'])
        # total_z_diff: The total Z of sample removed in microns (only cuts
        # during acquisitions are taken into account)
        self.total_z_diff = float(self.cfg['acq']['total_z_diff'])
        # stage_z_position: The current Z position of the microtome/stage.
        # This variable is updated when the stack is (re)started by reading the
        # current Z position from the microtome/stage hardware.
        self.stage_z_position = None
        # eht_off_after_stack: If set to True, switch off EHT automatically
        # after stack is completed.
        self.eht_off_after_stack = (
            self.cfg['acq']['eht_off_after_stack'].lower() == 'true')
        # Was previous acq interrupted by error or paused inbetween by user?
        self.acq_interrupted = (
            self.cfg['acq']['interrupted'].lower() == 'true')
        # acq_interrupted_at: Position provided as [grid_index, tile_index]
        self.acq_interrupted_at = json.loads(self.cfg['acq']['interrupted_at'])
        # tiles_acquired: List of tiles that were already acquired in the grid
        # in which the interruption occured.
        self.tiles_acquired = json.loads(self.cfg['acq']['tiles_acquired'])
        # grids_acquired: Grids (on the current slice) that had already been
        # acquired before the interruption occured.
        self.grids_acquired = json.loads(self.cfg['acq']['grids_acquired'])
        # mirror_drive: network/local drive for mirroring image data
        self.mirror_drive = self.cfg['sys']['mirror_drive']
        # mirror_drive_directory: same as base_dir, only drive letter changes
        self.mirror_drive_dir = os.path.join(
            self.mirror_drive, self.base_dir[2:])
        # send_metadata: True if metadata to be sent to metadata (VIME) server
        self.send_metadata = (
            self.cfg['sys']['send_metadata'].lower() == 'true')
        self.metadata_project_name = self.cfg['sys']['metadata_project_name']
        # The following two options (mirror drive, overviews) cannot be
        # enabled/disabled during a run.
        self.use_mirror_drive = (
            self.cfg['sys']['use_mirror_drive'].lower() == 'true')
        self.take_overviews = (
            self.cfg['acq']['take_overviews'].lower() == 'true')
        # The following options can be changed while acq is running
        self.use_email_monitoring = (
            self.cfg['acq']['use_email_monitoring'].lower() == 'true')
        self.use_debris_detection = (
            self.cfg['acq']['use_debris_detection'].lower() == 'true')
        self.ask_user_mode = (
            self.cfg['acq']['ask_user'].lower() == 'true')
        self.use_tcp = (
            self.cfg['acq']['use_tcp'].lower() == 'true')
        self.monitor_images = (
            self.cfg['acq']['monitor_images'].lower() == 'true')
        self.use_autofocus = (
            self.cfg['acq']['use_autofocus'].lower() == 'true')
        self.status_report_interval = int(
            self.cfg['monitoring']['report_interval'])
        # remote_check_interval: slice interval at which SBEMimage will check
        # e-mail account for remote commands
        self.remote_check_interval = int(
            self.cfg['monitoring']['remote_check_interval'])
        # Settings for sweeping when debris is detected
        self.max_number_sweeps = int(self.cfg['debris']['max_number_sweeps'])
        self.continue_after_max_sweeps = (
            self.cfg['debris']['continue_after_max_sweeps'].lower() == 'true')

        self.grid_current_label = ''
        self.grid_current_index = 0
        self.magc_mode = (self.cfg['sys']['magc_mode'].lower() == 'true')
        # Create text file for notes
        notes_file = os.path.join(self.base_dir, self.stack_name + '_notes.txt')
        if not os.path.isfile(notes_file):
            open(notes_file, 'a').close()
        # Binary masks for AFSS method
        self.img_masks = {}

    def init_acquisition(self):
        # autofocus and autostig status for the current slice
        self.autofocus_stig_current_slice = False, False

        # Focus parameters and magnification can be locked to certain
        # values while a grid is being acquired. If SBEMimage detects a
        # change (for example when the user accidentally touches a knob),
        # the correct values can be restored.
        self.wd_stig_locked = False
        self.mag_locked = False
        self.locked_wd = None
        self.locked_stig_x, self.locked_stig_y = None, None
        self.locked_mag = None

        # Global default settings for working distance and stimation,
        # initialized with the current settings read from the SEM
        self.wd_default = self.sem.get_wd()
        self.stig_x_default, self.stig_y_default = (
            self.sem.get_stig_xy())
        # The following variables store the current tile settings,
        # initialized with the defaults
        self.tile_wd = self.wd_default
        self.tile_stig_x = self.stig_x_default
        self.tile_stig_y = self.stig_y_default

        # Alternating plus/minus deltas for wd and stig, needed for
        # heuristic autofocus, otherwise set to 0
        self.wd_delta, self.stig_x_delta, self.stig_y_delta = 0, 0, 0
        # List of tiles to be processed for heuristic autofocus
        # during the cut cycle
        self.heuristic_af_queue = []
        # Reset current estimators and corrections
        self.autofocus.reset_heuristic_corrections()

        # Perform AFSS computations during cut cycle:
        self.afss_compute_drifts = False
        self.do_afss_corrections = False
        self.autofocus.reset_afss_corrections()
        self.afss_fail_counter = {FOCUS: -1, STIG_X: -1, STIG_Y: -1}

        # Discard previous tile statistics in image inspector that are
        # used for tile-by-tile comparisons and quality checks.
        self.img_inspector.reset_tile_stats()

        # Variable used for user response from Main Controls
        self.user_reply = None

        # first_ov[index] is True for each overview image index for which
        # the user will be asked to confirm that the first acquired image
        # is free from debris. After confirmation, first_ov[index] is set
        # to False.
        self.first_ov = [True] * self.ovm.number_ov

        # Track the durations for grabbing, mirroring and inspecting tiles.
        # If the durations deviate too much from expected values,
        # warnings are shown in the log.
        self.tile_grab_durations = []
        self.tile_mirror_durations = []
        self.tile_inspect_durations = []

    @property
    def base_dir(self):
        return self._base_dir

    @base_dir.setter
    def base_dir(self, new_base_dir):
        self._base_dir = new_base_dir
        # Extract the name of the stack from the base directory
        self.stack_name = self.base_dir[os.path.normpath(self.base_dir).rfind(os.sep) + 1:]

    def save_to_cfg(self):
        """Save current state of attributes to ConfigParser object cfg."""
        self.cfg['acq']['base_dir'] = self.base_dir
        self.cfg['acq']['paused'] = str(self.acq_paused)
        self.cfg['acq']['slice_counter'] = str(self.slice_counter)
        self.cfg['acq']['number_slices'] = str(self.number_slices)
        self.cfg['acq']['slice_thickness'] = str(self.slice_thickness)
        self.cfg['acq']['total_z_diff'] = str(self.total_z_diff)
        self.cfg['acq']['use_target_z_diff'] = str(self.use_target_z_diff)
        self.cfg['acq']['target_z_diff'] = str(self.target_z_diff)

        self.cfg['acq']['interrupted'] = str(self.acq_interrupted)
        self.cfg['acq']['interrupted_at'] = str(self.acq_interrupted_at)
        self.cfg['acq']['tiles_acquired'] = str(self.tiles_acquired)
        self.cfg['acq']['grids_acquired'] = str(self.grids_acquired)

        self.cfg['sys']['mirror_drive'] = self.mirror_drive
        self.cfg['sys']['use_mirror_drive'] = str(self.use_mirror_drive)
        self.cfg['sys']['send_metadata'] = str(self.send_metadata)
        self.cfg['sys']['metadata_project_name'] = self.metadata_project_name
        self.cfg['acq']['take_overviews'] = str(self.take_overviews)
        self.cfg['acq']['use_email_monitoring'] = str(
            self.use_email_monitoring)
        self.cfg['acq']['use_debris_detection'] = str(
            self.use_debris_detection)
        self.cfg['acq']['ask_user'] = str(self.ask_user_mode)
        self.cfg['acq']['use_tcp'] = str(self.use_tcp)
        self.cfg['acq']['monitor_images'] = str(self.monitor_images)
        self.cfg['acq']['use_autofocus'] = str(self.use_autofocus)
        self.cfg['acq']['eht_off_after_stack'] = str(self.eht_off_after_stack)
        self.cfg['monitoring']['report_interval'] = str(
            self.status_report_interval)
        self.cfg['monitoring']['remote_check_interval'] = str(
            self.remote_check_interval)
        self.cfg['debris']['max_number_sweeps'] = str(self.max_number_sweeps)
        self.cfg['debris']['continue_after_max_sweeps'] = str(
            self.continue_after_max_sweeps)

    def calculate_estimates(self):
        """Calculate the current electron dose (range), the dimensions of
        the stack, the estimated duration of the stack acquisition, the storage
        requirements, and the estimated date and time of completion.

        Returns:
            min_dose (float): Minimum electron dose of current stack setup
                              (usually occurs during OV acquisition)
            max_dose (float): Maximum electron dose of current stack setup
                              (usually occurs during grid acquisition)
            total_grid_area (float): Total area of selected tiles (in µm²)
            total_z (float): Total Z depth of target number of slices in µm
            total_data_in_GB (float): Size of the stack to be acquired (in GB)
            total_imaging_time (float): Total raw imaging time
            total_stage_move_time (float): Total duration of stage moves
            total_cut_time (float): Total time for cuts with the knife
            date_estimate (str): Date and time of expected completion
        """
        if self.use_target_z_diff:
            # calculate number of slices based on total Z difference, rounding down to nearest whole slice
            number_slices = math.floor((self.target_z_diff*1000)/self.slice_thickness)
        else:
            number_slices = self.number_slices
        N = number_slices
        if N == 0:  # 0 slices is a valid setting. It means: image the current
            N = 1  # surface, but do not cut afterwards.
        current = self.sem.target_beam_current
        min_dose = max_dose = None
        if self.microtome is not None:
            total_cut_time = (
                number_slices * self.microtome.full_cut_duration)
        else:
            total_cut_time = 0
        total_grid_area = 0
        total_data = 0
        total_stage_move_time = 0
        total_imaging_time = 0

        # Default estimate: overhead per acquired frame for saving the frame on
        # primary drive and for inspection
        overhead_per_frame = 1.0
        # Add 0.5 s per frame when mirroring files
        if self.use_mirror_drive:
            overhead_per_frame += 0.5

        max_offset_slice_number = max(
            self.gm.max_acq_interval_offset(),
            self.ovm.max_acq_interval_offset())
        max_interval_slice_number = max(
            self.gm.max_acq_interval(),
            self.ovm.max_acq_interval())

        # Calculate estimates until max_offset_slice_number, then starting from
        # max_offset_slice_number for max_interval_slice_number, then
        # extrapolate until target slice number N.

        def calculate_for_slice_range(from_slice, to_slice):
            """Run through stack (from_slice..to_slice) to calculate exact
            raw imaging time, stage move durations, and amount of image data.
            """
            imaging_time = 0
            stage_move_time = 0
            amount_of_data = 0
            # Start at stage position of OV 0
            x0, y0 = self.ovm[0].centre_sx_sy
            for slice_counter in range(from_slice, to_slice):
                if self.take_overviews:
                    # Run through all overviews
                    for ov_index in range(self.ovm.number_ov):
                        if (self.ovm[ov_index].slice_active(slice_counter)
                                and self.ovm[ov_index].active):
                            x1, y1 = self.ovm[ov_index].centre_sx_sy
                            stage_move_time += (
                                self.stage.stage_move_duration(x0, y0, x1, y1))
                            x0, y0 = x1, y1
                            imaging_time += self.ovm[ov_index].tile_cycle_time()
                            imaging_time += overhead_per_frame
                            frame_size = (self.ovm[ov_index].width_p()
                                          * self.ovm[ov_index].height_p())
                            amount_of_data += frame_size
                # Run through all grids
                for grid_index, grid in enumerate(self.gm):
                    if (grid.slice_active(slice_counter)
                            and grid.active):
                        for tile_index in grid.active_tiles:
                            x1, y1 = grid[tile_index].sx_sy
                            stage_move_time += (
                                self.stage.stage_move_duration(x0, y0, x1, y1))
                            x0, y0 = x1, y1
                        number_active_tiles = (
                            grid.number_active_tiles())
                        imaging_time += (
                            (grid.tile_cycle_time()
                            + overhead_per_frame)
                            * number_active_tiles)
                        frame_size = (grid.tile_width_p()
                                      * grid.tile_height_p())
                        amount_of_data += frame_size * number_active_tiles
                # Add time to move back to starting position
                if self.take_overviews:
                    x1, y1 = self.ovm[0].centre_sx_sy
                    stage_move_time += (
                        self.stage.stage_move_duration(x0, y0, x1, y1))
                    x0, y0 = x1, y1

            return imaging_time, stage_move_time, amount_of_data
        # ========= End of inner function calculate_for_slice_range() ==========

        if N <= max_offset_slice_number + max_interval_slice_number:
            # Calculate for all slices
            imaging_time_0, stage_move_time_0, amount_of_data_0 = (
                calculate_for_slice_range(0, N))
            imaging_time_1, stage_move_time_1, amount_of_data_1 = 0, 0, 0
        else:
            # First part (up to max_offset_slice_number)
            imaging_time_0, stage_move_time_0, amount_of_data_0 = (
                calculate_for_slice_range(0, max_offset_slice_number))
            # Fraction of remaining slices that are acquired in
            # regular intervals
            imaging_time_1, stage_move_time_1, amount_of_data_1 = (
                calculate_for_slice_range(
                    max_offset_slice_number,
                    max_offset_slice_number + max_interval_slice_number))
            # Extrapolate for the remaining number of slices
            if N > max_offset_slice_number + max_interval_slice_number:
                factor = ((N - max_offset_slice_number)
                          / max_interval_slice_number)
                imaging_time_1 *= factor
                stage_move_time_1 *= factor
                amount_of_data_1 *= factor

        total_imaging_time = imaging_time_0 + imaging_time_1
        total_stage_move_time = stage_move_time_0 + stage_move_time_1
        total_data = amount_of_data_0 + amount_of_data_1

        # Calculate grid area and electron dose range
        for grid_index, grid in enumerate(self.gm):
            number_active_tiles = grid.number_active_tiles()
            total_grid_area += (number_active_tiles
                                * grid.tile_width_d()
                                * grid.tile_height_d())
            dwell_time = grid.dwell_time
            pixel_size = grid.pixel_size
            dose = utils.calculate_electron_dose(
                current, dwell_time, pixel_size)
            if (min_dose is None) or (dose < min_dose):
                min_dose = dose
            if (max_dose is None) or (dose > max_dose):
                max_dose = dose

        if self.take_overviews:
            for ov_index in range(self.ovm.number_ov):
                dwell_time = self.ovm[ov_index].dwell_time
                pixel_size = self.ovm[ov_index].pixel_size
                dose = utils.calculate_electron_dose(
                    current, dwell_time, pixel_size)
                if (min_dose is None) or (dose < min_dose):
                    min_dose = dose
                if (max_dose is None) or (dose > max_dose):
                    max_dose = dose

        total_z = (number_slices * self.slice_thickness) / 1000
        total_data_in_GB = total_data / (10**9)
        total_duration = (
            total_imaging_time + total_stage_move_time + total_cut_time)

        # Calculate date and time of completion
        now = datetime.datetime.now()
        if self.use_target_z_diff:
            fraction_completed = self.total_z_diff / total_z
        else:
            fraction_completed = self.slice_counter / N
        remaining_time = int(total_duration * (1 - fraction_completed))
        completion_date = now + relativedelta(seconds=remaining_time)
        date_estimate = str(completion_date)[:19].replace(' ', ' at ')

        # Return all estimates, to be displayed in main window GUI
        return (min_dose, max_dose, total_grid_area, total_z, total_data_in_GB,
                total_imaging_time, total_stage_move_time, total_cut_time,
                date_estimate, remaining_time)

    def set_up_acq_subdirectories(self):
        """Set up and mirror all subdirectories for the stack acquisition."""
        subdirectory_list = [
            'meta',
            'meta/logs',
            'meta/stats',
            'overviews',
            'overviews/stub',
            'overviews/debris',
            'tiles',
            'tiles/rejected',
            'workspace',
            'workspace/viewport',
            'workspace/reslices'
        ]
        # Create the directories in the base directory and the mirror drive
        # (if applicable).
        success, exception_str = utils.create_subdirectories(
            self.base_dir, subdirectory_list)
        if not success:
            # Use transmit() here to add a message to the log instead of
            # add_to_main_log() because main log file is not open yet.
            # TODO: with improved logging this is no longer needed -> remove?
            self.main_controls_trigger.transmit(utils.format_log_entry(
                'CTRL: Error while creating subdirectories: ' + exception_str))
            self.pause_acquisition(1)
            self.error_state = Error.primary_drive
        elif self.use_mirror_drive:
            success, exception_str = utils.create_subdirectories(
                self.mirror_drive_dir, subdirectory_list)
            if not success:
                self.main_controls_trigger.transmit(utils.format_log_entry(
                    'CTRL: Error while creating subdirectories on mirror '
                    'drive: ' + exception_str))
                self.pause_acquisition(1)
                self.error_state = Error.mirror_drive

    def set_up_acq_logs(self):
        """Create all acquisition log files and copy them to the mirror drive
        if applicable.
        """
        # Get timestamp for this run
        timestamp = str(datetime.datetime.now())[:22].translate(
            {ord(i):None for i in ' :.'})

        try:
            # Note that the config file and the gridmap file are only saved once
            # at the beginning of each run. The other log files are updated
            # continously during the run.

            # Save current configuration file with timestamp in log folder
            config_filename = os.path.join(
                self.base_dir, 'meta', 'logs', 'config_' + timestamp + '.txt')
            with open(config_filename, 'w') as f:
                self.cfg.write(f)
            # Save current grid setup
            gridmap_filename = self.gm.save_tile_positions_to_disk(
                self.base_dir, timestamp)

            # Create main log file, in which all entries are saved.
            # No line limit.
            self.main_log_filename = os.path.join(
                self.base_dir, 'meta', 'logs', 'log_' + timestamp + '.txt')
            # recent_log_filename: Log file for most recent entries shown in
            # the GUI (used for e-mail status reports and error reports).
            # Default max. number of lines is 2000. Can be set
            # in cfg['monitoring']['max_log_line_count'].
            self.recent_log_filename = os.path.join(
                self.base_dir, 'meta', 'logs',
                'log_' + timestamp + '_mostrecent.txt')
            # A buffer_size of 1 ensures that all log entries are immediately
            # written to disk
            buffer_size = 1
            self.main_log_file = open(self.main_log_filename, 'w', buffer_size)
            # Set up imagelist file, which contains the paths, file names and
            # positions of all acquired tiles
            self.imagelist_filename = os.path.join(
                self.base_dir, 'meta', 'logs',
                'imagelist_' + timestamp + '.txt')
            self.imagelist_file = open(self.imagelist_filename,
                                       'w', buffer_size)
            # Set up overview imagelist file, which contains the paths, file names and
            # positions of all acquired overviews
            self.imagelist_ov_filename = os.path.join(
                self.base_dir, 'meta', 'logs',
                'imagelist_ov_' + timestamp + '.txt')
            self.imagelist_ov_file = open(self.imagelist_ov_filename,
                                          'w', buffer_size)
            # Incident log for warnings, errors and debris detection events
            # (All incidents are also logged in the main log file.)
            self.incident_log_filename = os.path.join(
                self.base_dir, 'meta', 'logs',
                'incident_log_' + timestamp + '.txt')
            self.incident_log_file = open(self.incident_log_filename,
                                          'w', buffer_size)
            self.metadata_filename = os.path.join(
                self.base_dir, 'meta', 'logs', 'metadata_' + timestamp + '.txt')
            self.metadata_file = open(self.metadata_filename, 'w', buffer_size)
        except Exception as e:
            self.log('CTRL', f'Error while setting up log files: {e}', 'error')
            self.pause_acquisition(1)
            self.error_state = Error.primary_drive
        else:
            if self.use_mirror_drive:
                # Copy all log files to mirror drive
                self.mirror_files([
                    config_filename,
                    gridmap_filename,
                    self.main_log_filename,
                    self.imagelist_filename,
                    self.imagelist_ov_filename,
                    self.incident_log_filename,
                    self.metadata_filename])
                # Create file handle for imagelist files on mirror drive.
                # The imagelist files on the mirror drive are updated continously.
                # The other logfiles are copied at the end of each run.
                try:
                    self.mirror_imagelist_file = open(os.path.join(
                        self.mirror_drive, self.imagelist_filename[2:]),
                        'w', buffer_size)
                    self.mirror_imagelist_ov_file = open(os.path.join(
                        self.mirror_drive, self.imagelist_ov_filename[2:]),
                        'w', buffer_size)
                except Exception as e:
                    self.log(
                        'CTRL',
                        'Error while creating imagelist files on mirror '
                        f'drive: {e}',
                        'error')
                    self.pause_acquisition(1)
                    self.error_state = Error.mirror_drive

    def set_up_afss_masks(self):
        # Create and store binary circular masks for AFSS
        for mask_id, mask_size in self.gm.tile_sizes.items():
            mask_filename = os.path.join(
                self.base_dir, 'meta', 'stats', mask_id + constants.TEMP_IMAGE_FORMAT)

            # TODO: improve performance by checking if self.img_masks[mask_id] is already set?
            # Potential alternative: if only doing this only once while SBEMimage is running,
            # and doesn't take super long, then it is not necessary to store the masks to file at all
            # (and avoid any potential issues in case the mask is changed in the future)

            if os.path.exists(mask_filename):
                mask = imread(mask_filename)
            else:
                mask = utils_afss.create_mask(mask_size)
                try:
                    imwrite(mask_filename, mask)
                except Exception as e:
                    self.log('CTRL', f'Failed to save AFSS mask: {e}', 'error')
                    self.error_state = Error.autofocus_afss
            self.img_masks[mask_id] = mask

    def mirror_files(self, file_list):
        """Copy files in file_list to mirror drive, keep relative path."""
        try:
            for file_name in file_list:
                dst_file_name = os.path.join(self.mirror_drive, file_name[2:])
                utils.validate_output_path(dst_file_name, is_file=True)
                shutil.copy(file_name, dst_file_name)
        except Exception as e:
            utils.log_warning('CTRL', 'WARNING (Could not mirror file(s))')
            self.add_to_incident_log('WARNING (Could not mirror file(s))')
            sleep(2)
            # Try again
            try:
                for file_name in file_list:
                    dst_file_name = os.path.join(
                        self.mirror_drive, file_name[2:])
                    shutil.copy(file_name, dst_file_name)
            except Exception as e:
                self.log(
                    'CTRL',
                    f'Copying file(s) to mirror drive failed: {e}',
                    'error')
                self.pause_acquisition(1)
                self.error_state = Error.mirror_drive

    def load_acq_notes(self):
        """Read the contents of the notes text file and return them. Return
        None if the file does not exist.
        """
        notes_file = os.path.join(self.base_dir, self.stack_name + '_notes.txt')
        if not os.path.isfile(notes_file):
            return None
        with open(notes_file, mode='r') as f:
            notes = f.read()
        return notes

    def save_acq_notes(self, contents):
        """Save contents to the acquisition notes text file."""
        notes_file = os.path.join(self.base_dir, self.stack_name + '_notes.txt')
        with open(notes_file, mode='w') as f:
            f.write(contents)
        if self.use_mirror_drive:
            self.mirror_files([notes_file])

    # ====================== STACK ACQUISITION THREAD run() ========================

    def run(self):
        # override exception catching to reset GUI on error
        try:
            self.run_acquisition()
        except:
            utils.log_exception("Exception")
            # Reset GUI
            self.main_controls_trigger.transmit('ACQ NOT IN PROGRESS')

    def run_acquisition(self):
        """Run acquisition in a thread started from MainControls.py."""

        self.reset_error_state()
        self.pause_state = None

        if self.use_mirror_drive:
            # Update the mirror drive directory. Both mirror drive and
            # base directory may have changed.
            self.mirror_drive_dir = os.path.join(
                self.mirror_drive, self.base_dir[2:])

        self.set_up_acq_subdirectories()
        self.set_up_acq_logs()
        self.set_up_afss_masks()

        # Proceed if no error has occurred during setup of folders and logs
        if self.error_state == Error.none:
            self.init_acquisition()

            # Start log for this run
            self.main_log_file.write('*** SBEMimage log for acquisition '
                                     + self.base_dir + ' ***\n\n')
            if self.acq_paused:
                utils.log_info('CTRL', 'Stack restarted.')
                self.main_log_file.write(
                    '\n*** STACK ACQUISITION RESTARTED ***\n')
                self.add_to_main_log('CTRL: Stack restarted.')
                if self.autofocus.afss_active and self.autofocus.method != 4:
                    self.autofocus.afss_active = False                
                self.acq_paused = False
                self.autofocus.acquisition_running = True                
            else:
                utils.log_info('CTRL', 'Stack started.')
                self.main_log_file.write(
                    '\n*** STACK ACQUISITION STARTED ***\n')
                self.add_to_main_log('CTRL: Stack started.')
                self.autofocus.acquisition_running = True

            if self.use_mirror_drive:
                utils.log_info(
                    'CTRL',
                    'Mirror drive active: '
                    + self.mirror_drive_dir)

            # Save current configuration to disk:
            # Send signal to call save_settings() in MainControls.py
            self.main_controls_trigger.transmit('SAVE CFG')
            # Update progress bar and slice counter in Main Controls GUI
            self.main_controls_trigger.transmit('UPDATE PROGRESS')

            # Create metadata summary for this run, write it to disk and send it
            # to remote (VIME) server (if feature enabled).
            timestamp = int(time())
            grid_list = []
            grid_origin_list = []
            rotation_angle_list = []
            pixel_size_list = []
            dwell_time_list = []
            for grid_index, grid in enumerate(self.gm):
                grid_list.append(str(grid_index).zfill(constants.GRID_DIGITS))
                grid_origin_list.append(grid.origin_sx_sy.tolist())
                rotation_angle_list.append(grid.rotation)
                pixel_size_list.append(grid.pixel_size)
                dwell_time_list.append(grid.dwell_time)
            session_metadata = {
                'timestamp': timestamp,
                'eht': self.sem.target_eht,
                'beam_current': self.sem.target_beam_current,
                'wd_stig_xy_default': [self.wd_default,
                                       self.stig_x_default,
                                       self.stig_y_default],
                'slice_thickness': self.slice_thickness,
                'grids': grid_list,
                'grid_origins': grid_origin_list,
                'rotation_angles': rotation_angle_list,
                'pixel_sizes': pixel_size_list,
                'dwell_times': dwell_time_list,
                'contrast': self.sem.bsd_contrast,
                'brightness': self.sem.bsd_brightness,
                'email_addresses: ': self.notifications.user_email_addresses
                }
            self.metadata_file.write('SESSION: ' + str(session_metadata) + '\n')
            if self.send_metadata:
                status, exc_str = self.notifications.send_session_metadata(
                    self.metadata_project_name, self.stack_name,
                    session_metadata)
                if status == 100:
                    self.error_state = Error.metadata_server
                    self.pause_acquisition(1)
                    self.log(
                        'CTRL',
                        'Error sending session metadata '
                        f'to server. {exc_str}',
                        'error')
                elif status == 200:
                    self.log(
                        'CTRL',
                        'Session data sent. '
                        'Metadata server active.')

            # Set SEM to target high voltage and beam current.
            # EHT is assumed to be on at this point (PreStackDlg checks if EHT
            # is on when user wants to start the acq.)
            success = self.sem.apply_beam_settings()
            if not success:
                self.error_state = self.sem.error_state
                self.error_info = self.sem.error_info
                self.sem.reset_error_state()
                self.pause_acquisition(1)
                self.log(
                    'SEM',
                    'ERROR: Could not apply '
                    'beam settings.',
                    'error')
            else:
                self.sem.set_beam_blanking(True)
                sleep(1)

            # Check preconditions for AFSS autofocus method
            if self.use_autofocus and self.autofocus.method == 4:
                _ = self.afss_validate_ref_tiles()
                
            # Initialize focus parameters for all grids with defaults, but only
            # for those tiles that have not yet been initialized (there may be
            # existing focus settings from a previous run that must not be
            # overwritten!)
            for grid_index, grid in enumerate(self.gm):
                if not grid.use_wd_gradient:
                    grid.set_wd_stig_xy_for_uninitialized_tiles(
                        self.wd_default,
                        [self.stig_x_default, self.stig_y_default])
                else:
                    # Set stig values to defaults for each tile if focus
                    # gradient is used, but don't change working distance
                    # because wd is calculated with gradient parameters.
                    grid.set_stig_xy_for_all_tiles(
                        [self.stig_x_default, self.stig_y_default])

            # Show current focus/stig settings in the log
            self.log('SEM',
                     'Current ' + utils.format_wd_stig(
                      self.wd_default, self.stig_x_default, self.stig_y_default))

            if self.microtome is not None:
                # Make sure DM script uses the correct motor speeds
                # (When script crashes, default motor speeds are used.)
                if self.microtome.device_name == 'Gatan 3View':
                    success = self.microtome.update_motor_speeds_in_dm_script()
                    if not success:
                        self.error_state = self.microtome.error_state
                        self.error_info = self.microtome.error_info
                        self.microtome.reset_error_state()
                        self.pause_acquisition(1)
                        self.log(
                            'STAGE',
                            'ERROR: Could not update '
                            'XY motor speeds.',
                            'error')

                # Get current Z position of microtome/stage
                self.stage_z_position = self.stage.get_z()
                if self.stage_z_position is None or self.stage_z_position < 0:
                    # Try again
                    sleep(1)
                    self.stage_z_position = self.stage.get_z()
                    if self.stage_z_position is None or self.stage_z_position < 0:
                        self.error_state = Error.dm_comm_retval
                        self.stage.reset_error_state()
                        self.pause_acquisition(1)
                        self.log(
                            'STAGE',
                            'Error reading initial Z position.',
                            'error')
                        self.log(
                            'STAGE',
                            'Please ensure that the Z position is positive.'
                            'warning')

                # Check for Z mismatch
                if self.microtome.error_state == Error.mismatch_z:
                    self.microtome.reset_error_state()
                    self.error_state = Error.mismatch_z
                    self.pause_acquisition(1)
                    # Show warning dialog in Main Controls GUI
                    self.main_controls_trigger.transmit('Z WARNING')

            # Show current stage position (Z and XY) in Main Controls GUI
            self.main_controls_trigger.transmit('UPDATE Z')
            self.stage.get_xy()  # calling stage.get_xy() updates last_known_xy
            self.main_controls_trigger.transmit('UPDATE XY')

            # If an interruption occurred during the previous run and the
            # interruption occurred in a grid that is now deleted,
            # delete the interruption point.
            if (self.acq_interrupted
                    and self.acq_interrupted_at[0] >= self.gm.number_grids):
                self.log(
                    'CTRL',
                    f'Interruption point {str(self.acq_interrupted_at)} '
                    'reset because affected grid has been deleted.',
                    'warning')
                self.acq_interrupted = False
                self.interrupted_at = []
                self.tiles_acquired = []

            if self.gm.array_mode:
                self.sem.set_mode_normal()

            # Define first activation of the AFSS series in case of non-zero slice offset
            if self.use_autofocus and self.autofocus.method == 4:
                self.afss_validate_ref_tiles()
                self.autofocus.afss_next_activation = self.slice_counter + self.autofocus.afss_offset
                msg = f'Automated {AFSS_LABELS[self.autofocus.afss_mode]} series will start ' \
                      f'at slice: {self.autofocus.afss_next_activation}'
                self.log('CTRL', msg)


        # ========================= ACQUISITION LOOP ===========================

        while not (self.acq_paused or self.stack_completed):
            # Add line with stars in log file as a visual clue when a new
            # slice begins and show current slice counter and Z position.
            
            # ======================= TCP Remote Control ===========================
            utils.log_info('CTRL', 'Checking for TCP remote commands.')
            if self.use_tcp:
                success, error_msg = self.run_tcp_exchange()
                if not success:
                    self.error_state = Error.tcp_remote
                    self.pause_acquisition(1)
                    self.log('CTRL', f'{error_msg}. Pausing acquisition.', 'error')
                    
            # ===================== End of TCP Remote Control ======================

            msg = f'slice {self.slice_counter}'
            if self.stage_z_position is not None:
                msg += f', Z:{self.stage_z_position:6.3f}'

            self.log('CTRL',
                     '****************************************')
            self.log('CTRL', msg)

            # Counter for maintenance moves
            interval_counter_before = ((
                self.stage.total_xyz_move_counter[0][0]      # total X moves
                + self.stage.total_xyz_move_counter[1][0])   # total Y moves
                // self.stage.maintenance_move_interval)

            # First, acquire all overviews. On the first slice when (re)starting
            # an acquisition, the user will be asked to confirm that the
            # overviews are free from debris. All overviews are inspected and
            # debris detection is performed if enabled.
            if self.take_overviews:
                self.acquire_all_overviews()

            # Next, acquire all grids. If there was an interruption during the
            # previous run, the acquisition will resume at the interruption
            # point. Autofocus will be used for the grid acquision if enabled.
            self.acquire_all_grids()

            # Save a screenshot of the current content of the Viewport window
            # (saved in \workspace\viewport). The file is used for status
            # and error reports when e-mail monitoring is active.
            self.save_viewport_screenshot()

            # =========== E-mail monitoring / Receive server message ===========

            report_scheduled = (
                self.slice_counter % self.status_report_interval == 0)

            # If remote commands are enabled, check email account
            if (self.use_email_monitoring
                    and self.notifications.remote_commands_enabled
                    and self.slice_counter % self.remote_check_interval == 0):
                self.log('CTRL', 'Checking for remote commands.')
                self.process_remote_commands()

            # Send status report if scheduled or requested by remote command
            if (self.use_email_monitoring
                    and (self.slice_counter > 0)
                    and (report_scheduled or self.report_requested)):
                send_success, send_error, cleanup_success, cleanup_error = (
                    self.notifications.send_status_report(
                        self.base_dir, self.stack_name, self.slice_counter,
                        self.recent_log_filename, self.incident_log_filename,
                        self.vp_screenshot_filename))
                if send_success:
                    utils.log_info('CTRL', 'Status report e-mail sent.')
                else:
                    utils.log_error('CTRL', 'ERROR sending status report e-mail: '
                                    + send_error)
                if not cleanup_success:
                    utils.log_warning('CTRL', 'ERROR while trying to remove '
                                              'temporary file: ' + cleanup_error)
                self.report_requested = False

            if self.send_metadata:
                # If metadata server is enabled, check for messages and
                # process them.
                self.receive_msg_from_metadata_server()

            # Check if this is a single-slice acquisition -> NO CUT
            if self.number_slices == 0:
                self.pause_acquisition(1)

            # =========================== CUTTING ==============================

            if self.pause_state != 1 and self.error_state == Error.none:
                if self.microtome is not None:
                    # The method do_cut() carries out the cut cycle with error
                    # handling. Important: During the cut cycle, tiles are
                    # processed for the heuristic autofocus (if enabled).
                    # After a successful cut cycle, the slice_counter is
                    # increased (+1).
                    self.do_cut()

                if self.error_state == Error.none:
                    # Reset interruption status if cut completed without error
                    self.acq_interrupted = False
                    self.acq_interrupted_at = []
                    self.tiles_acquired = []
                    self.grids_acquired = []
                    # Confirm slice completion
                    self.confirm_slice_complete()
            # Imaging and cutting for the current slice have finished.
            # Save current configuration to disk, update progress in GUI,
            # and check if stack has been completed.
            self.main_controls_trigger.transmit('SAVE CFG')
            self.main_controls_trigger.transmit('UPDATE PROGRESS')

            if self.use_target_z_diff:
                # stop when cutting another slice at the current thickness would exceed the target z depth
                if (self.total_z_diff + (self.slice_thickness/1000)) > self.target_z_diff:
                    self.stack_completed = True
            else:
                if self.slice_counter == self.number_slices:
                    self.stack_completed = True

            # Copy log file to mirror disk
            # (Error handling in self.mirror_files())
            if self.use_mirror_drive:
                self.mirror_files([self.main_log_filename])
            sleep(0.1)

            # If enabled do maintenance moves at specified intervals
            if self.stage.use_maintenance_moves:
                interval_counter_after = ((
                    self.stage.total_xyz_move_counter[0][0]
                    + self.stage.total_xyz_move_counter[1][0])
                    // self.stage.maintenance_move_interval)
                if interval_counter_after > interval_counter_before:
                    self.do_maintenance_moves()

        # ===================== END OF ACQUISITION LOOP ========================

        if self.use_autofocus:
            # Do final autofocus adjustments and show updated working distances
            for grid_index, grid in enumerate(self.gm):
                self.do_autofocus_adjustments(grid_index)
            self.main_controls_trigger.transmit('DRAW VP')
            if self.autofocus.method == 1:
                # Clear deltas and set focus parameters to defaults
                self.wd_delta, self.stig_x_delta, self.stig_y_delta = 0, 0, 0
                self.set_default_wd_stig()

        if self.error_state != Error.none:
            # If an error has occurred, show a message in the GUI and send an
            # e-mail alert if e-mail monitoring is active.
            self.process_error_state()

        if self.stack_completed and not self.number_slices == 0:
            self.log('CTRL', 'Stack completed.')
            self.main_controls_trigger.transmit('COMPLETION STOP')
            self.autofocus.acquisition_running = False
            if self.autofocus.afss_active:
                self.autofocus.afss_set_orig_wd_stig()
                self.autofocus.reset_afss_corrections()
                self.log('CTRL', 'Resetting original WD/Stig values to reference tiles.')
            if self.use_email_monitoring:
                # Send notification email
                msg_subject = 'Stack ' + self.stack_name + ' COMPLETED.'
                success, error_msg = self.notifications.send_email(
                    msg_subject, '')
                if success:
                    self.log('CTRL', 'Notification e-mail sent.')
                else:
                    self.log('CTRL',
                             f'ERROR sending notification email: {error_msg}',
                             'error')
            if self.eht_off_after_stack:
                self.sem.turn_eht_off()
                self.log('SEM',
                         'EHT turned off after stack completion.')

        if self.acq_paused:
            self.log('CTRL', 'Stack paused.')
            # Reset AFSS series and set original WD/Stig to ref. tiles if the acquisition is paused during AFSS run
            self.autofocus.acquisition_running = False
            if self.autofocus.afss_active:
                self.autofocus.afss_set_orig_wd_stig()
                self.autofocus.reset_afss_corrections()
                self.log('CTRL', 'Resetting original WD/Stig values to reference tiles.')
                self.autofocus.afss_active = False
            # For delayed AFSS activation
            self.autofocus.afss_next_activation = self.slice_counter + self.autofocus.afss_offset

        # Update acquisition status in Main Controls GUI
        self.main_controls_trigger.transmit('ACQ NOT IN PROGRESS')

        # Send signal to metadata sever that session has been stopped
        if self.send_metadata:
            session_stopped_status = {
                'timestamp': int(time()),
                'error_state': str(self.error_state)
            }
            status, exc_str = self.notifications.send_session_stopped(
                self.metadata_project_name, self.stack_name,
                session_stopped_status)
            if status == 100:
                self.error_state = Error.metadata_server
                self.pause_acquisition(1)
                self.log('CTRL',
                         'Error sending "session stopped" '
                         f'signal to VIME server. {exc_str}',
                         'error')

        # Add last entry to main log
        self.main_log_file.write('*** END OF LOG ***\n')

        # Copy log files to mirror drive. Error handling in self.mirror_files()
        if self.use_mirror_drive:
            self.mirror_files([self.main_log_filename,
                               self.incident_log_filename,
                               self.metadata_filename])
        # Close all log files
        if self.main_log_file is not None:
            self.main_log_file.close()
        if self.imagelist_file is not None:
            self.imagelist_file.close()
        if self.imagelist_ov_file is not None:
            self.imagelist_ov_file.close()
        if self.use_mirror_drive and self.mirror_imagelist_file is not None:
            self.mirror_imagelist_file.close()
            self.mirror_imagelist_ov_file.close()
        if self.incident_log_file is not None:
            self.incident_log_file.close()
        if self.metadata_file is not None:
            self.metadata_file.close()

    # ================ END OF STACK ACQUISITION THREAD run() ===================

    def process_remote_commands(self):
        """Check if user has sent an e-mail with a command to the e-mail
        account associated with this setup (see system configuration).
        Currently implemented: User can pause the acquisition or request a
        status report.
        """
        command = self.notifications.get_remote_command()
        if command in ['stop', 'pause']:
            # Send a confirmation e-mail to the account that receives the remote
            # commands. This moves the e-mail containing the command down in the
            # inbox, so that it won't be read again.
            self.notifications.send_email('Command received', '', [],
                                          [self.notifications.email_account])
            # Pause acquisition after current slice is complete (pause_state 2)
            # unless pause command pause_state 1 is already active
            if self.pause_state != 1:
                self.pause_acquisition(2)
            success, error_msg = self.notifications.send_email(
                'Remote stop', 'The acquisition was paused remotely.')
            if not success:
                self.log(
                    'CTRL',
                    f'Error sending confirmation email: {error_msg}',
                    'error')
            # Signal to Main Controls that acquisition paused remotely
            self.main_controls_trigger.transmit('REMOTE STOP')
        elif command in ['continue', 'start', 'restart']:
            pass
            # TODO: let user continue paused acq with remote command
        elif command == 'report':
            self.log('CTRL', 'REPORT remote command received.')
            self.notifications.send_email('Command received', '', [],
                                          [self.notifications.email_account])
            self.report_requested = True
        elif command == 'ERROR':
            self.log(
                'CTRL',
                'ERROR checking for remote commands.',
                'error')

    def process_error_state(self):
        """Add error messages to the main log and the incident log and send a
        notification email. A pop-up alert message is shown in the Main
        Controls windows.
        """
        error_str = Errors[self.error_state]
        self.log(
            'CTRL',
            f'ERROR ({error_str})',
            'error')
        self.add_to_incident_log(f'ERROR ({error_str})')

        # Send notification e-mail
        if self.use_email_monitoring:
            status_msg1, status_msg2 = self.notifications.send_error_report(
                self.stack_name, self.slice_counter, self.error_state,
                self.recent_log_filename, self.vp_screenshot_filename)
            self.log('CTRL', status_msg1)
            if status_msg2:
                self.log('CTRL', status_msg2)
        # Send signal to Main Controls that there was an error.
        self.main_controls_trigger.transmit('ERROR PAUSE')
        
    def run_tcp_exchange(self):
        """Send the current state to the TCP server and execute the commands in its reply.
        Return (success, error message).
        """
        try:
            res = self.send_data_tcp()
            self.process_tcp_commands(res.get('commands', []))
        except Exception as exc:
            # The reply is external input: whatever it causes must not end an unattended acquisition
            return False, f'TCP remote control failed: {type(exc).__name__}: {exc}'
        return True, ''

    def send_data_tcp(self):
        res = self.tcp_remote.send({
            'paused': self.pause_state != 0,
            'z_depth': self.stage.get_z(),
            'overviews': {'number_ov': self.ovm.number_ov,
                          'ov_coords': self.get_ov_coords(),
                          'ov_dirs': self.get_ov_dirs()},
            'slice_thickness': self.slice_thickness
            })
        return res
        
    def process_tcp_commands(self, commands):
        for cmd in commands:
            utils.log_info('CTRL', 'Processing TCP command: ' + str(cmd['msg']))
            msg = cmd['msg']
            args = cmd.get('args', [])
            kwargs = cmd.get('kwargs', {})
            if msg == 'PAUSE':
                self.pause_acquisition(*args, **kwargs)
            elif msg == 'ACTIVATE ARRAY GRID':
                self.gm.array_activate_grids(*args, **kwargs)
                self.main_controls_trigger.transmit('DRAW VP')
            elif msg == 'DEACTIVATE ARRAY GRID':
                self.gm.array_deactivate_grids(*args, **kwargs)
                self.main_controls_trigger.transmit('DRAW VP')
            elif msg == 'SET SLICE THICKNESS':
                self.set_slice_thickness(*args, **kwargs)
                self.main_controls_trigger.transmit('SHOW CURRENT SETTINGS')
            elif msg == 'SET OV INTERVAL':
                self.set_ov_interval(*args, **kwargs)
                self.main_controls_trigger.transmit('SHOW CURRENT SETTINGS')
            elif msg == 'UPDATE GRID TILES WITH MASK':
                self.gm.update_grid_tiles_with_mask(*args, **kwargs)
                self.main_controls_trigger.transmit('DRAW VP')
            elif msg == 'ADD ARRAY GRID':
                self.gm.add_new_grid_from_overview_roi(*args, **kwargs)
                self.main_controls_trigger.transmit('GRID SETTINGS CHANGED')
                self.main_controls_trigger.transmit('DRAW VP')
            elif msg == 'DELETE ALL ARRAY GRIDS':
                self.gm.delete_array_grids(*args, **kwargs)
                self.main_controls_trigger.transmit('GRID SETTINGS CHANGED')
                self.main_controls_trigger.transmit('DRAW VP')
            elif msg == 'ACTIVATE OV':
                self.ovm.activate_overview(*args, **kwargs)
                self.main_controls_trigger.transmit('DRAW VP')
            elif msg == 'DEACTIVATE OV':
                self.ovm.deactivate_overview(*args, **kwargs)
                self.main_controls_trigger.transmit('DRAW VP')
            else:
                utils.log_warning('CTRL', f'Unknown TCP command ignored: {msg}')
    
    def get_ov_dirs(self):
        overview_dirs = []
        for ov_idx in range(self.ovm.number_ov):
            ov_dir = utils.ov_save_path(self.base_dir, self.stack_name, ov_idx, 0)
            overview_dirs.append(os.path.dirname(ov_dir))
        return overview_dirs
            
    def set_ov_interval(self, ov_idx, interval):
        self.ovm[ov_idx].acq_interval = interval
    
    def set_slice_thickness(self, thickness):
        self.slice_thickness = thickness
    
    def get_ov_coords(self):
        bboxes = []
        for ov_idx in range(self.ovm.number_ov):
            bbox = self.ovm[ov_idx].bounding_box()
            bboxes.append(bbox[:2])
        return bboxes

    def do_cut(self):
        """Carry out a single cut. This function is called at the end of a slice
        when the microtome is active and skipped if the SEM stage is active.
        During the cut cycle, all tiles in self.heuristic_af_queue are
        processed for the heuristic autofocus (if enabled).
        """
        old_stage_z_position = self.stage_z_position
        # Move to new Z position. stage_z_position stores Z position in microns.
        # slice_thickness is provided in nanometres!
        self.stage_z_position = (self.stage_z_position
                                 + (self.slice_thickness / 1000))
        self.log(
            'STAGE',
            f'Move to new Z: {self.stage_z_position:.3f}')
        self.microtome.move_stage_to_z(self.stage_z_position)
        # Show new Z position in Main Controls GUI
        self.main_controls_trigger.transmit('UPDATE Z')
        # Check if there were microtome errors
        self.error_state = self.microtome.error_state
        if self.error_state in [Error.dm_comm_response, Error.stage_z]:
            self.log(
                'STAGE',
                'Problem during Z move. Trying again.',
                'error')
            # Update incident log in Viewport with warning message
            self.add_to_incident_log(
                f'WARNING (Z move, error {self.error_state})')
            self.error_state = Error.none
            self.microtome.reset_error_state()
            # Try again after three-second delay
            sleep(3)
            self.microtome.move_stage_to_z(self.stage_z_position)
            self.main_controls_trigger.transmit('UPDATE Z')
            # Read new error_state
            self.error_state = self.microtome.error_state

        start_cut = time()
        if self.error_state == Error.none:
            self.log(
                'KNIFE',
                f'Cutting in progress ({self.slice_thickness})'
                ' nm cutting thickness).')
            # Do the full cut cycle (near, cut, retract, clear)
            self.microtome.do_full_cut()
            # Process tiles for AFSS autofocus
            self.process_afss_autofocus()
            # Process tiles for heuristic autofocus during cut
            if self.heuristic_af_queue:
                self.process_heuristic_af_queue()
                # Apply all corrections to tiles
                self.log(
                    'CTRL',
                    'Applying corrections to WD/STIG.')
                self.autofocus.apply_heuristic_tile_corrections()
                # If there were jumps in WD/STIG above the allowed thresholds
                # (error 507), add message to the log.
                if self.error_state == Error.wd_stig_difference:
                    self.log(
                        'CTRL',
                        'Error: Differences in WD/STIG too large.',
                        'error')
            else:
                # TODO: why is that? all microtomes already wait for completion during do_full_cut.
                if not self.microtome.device_name == 'GCIB':
                    sleep(self.microtome.full_cut_duration)
                else:
                    self.log('GCIB', 'Omitting post-cut sleep.')
            cut_cycle_delay = self.microtome.check_cut_cycle_status()
            if cut_cycle_delay is not None and cut_cycle_delay > 0:
                self.log(
                    'KNIFE',
                    f'Warning: Cut cycle took {cut_cycle_delay} s '
                    'longer than specified.')
                self.add_to_incident_log(
                    f'WARNING (Cut cycle took {cut_cycle_delay} s too long.)')
            if self.microtome.error_state != Error.none:
                # Error state may be 507 at this point (after heuristic
                # adjustments), but an error during the cutting cycle is more
                # critical, so the error state will be overwritten with the
                # microtome's error state.
                self.error_state = self.microtome.error_state
                self.microtome.reset_error_state()
        if self.error_state != Error.none and self.error_state != Error.wd_stig_difference and self.error_state != Error.autofocus_afss:
            self.log('CTRL', 'Error during cut cycle.', 'error')
            self.log(
                'STAGE',
                'Attempt to move back to previous Z: '
                f'{old_stage_z_position:.3f}')
            # Try to move back to previous Z position
            self.microtome.move_stage_to_z(old_stage_z_position)
            self.main_controls_trigger.transmit('UPDATE Z')
            self.microtome.reset_error_state()
            self.pause_acquisition(1)
        else:
            cut_duration = time() - start_cut
            if cut_duration < 60:
                cut_duration_str = f'{cut_duration:.1f} s'
            else:
                cut_duration_str = f'{cut_duration / 60:.2f} min'
            self.log(
                'KNIFE',
                'Cut completed after '
                + cut_duration_str)
            self.slice_counter += 1
            self.total_z_diff += self.slice_thickness/1000
        sleep(1)

    def do_maintenance_moves(self, manual_run=False):
        """Move XY motors over the entire XY range."""
        if not manual_run:
            self.log(
                'STAGE',
                'Carrying out XY stage maintenance moves.')
        # First move to origin
        self.stage.move_to_xy((0, 0))
        # Show new stage coordinates in GUI
        self.main_controls_trigger.transmit('UPDATE XY')
        # Move to minimum X and Y coordinates
        self.stage.move_to_xy((self.stage.limits[0], self.stage.limits[2]))
        self.main_controls_trigger.transmit('UPDATE XY')
        # Move to maximum X and Y coordinates
        self.stage.move_to_xy((self.stage.limits[1], self.stage.limits[3]))
        self.main_controls_trigger.transmit('UPDATE XY')
        # Move back to the origin
        self.stage.move_to_xy((0, 0))
        self.main_controls_trigger.transmit('UPDATE XY')
        if not manual_run:
            self.log(
                'STAGE',
                'XY stage maintenance moves completed.')
            self.log(
                'STAGE',
                'Next maintenance cycle after '
                f'{self.microtome.maintenance_move_interval} XY moves.')
        if manual_run:
            # Signal to Main Controls that run is complete
            self.main_controls_trigger.transmit('MAINTENANCE FINISHED')

    def confirm_slice_complete(self):
        """Confirm that the current slice is completely acquired without error
        and that the surface was cut. Write entry to metadata file and send
        notification to metadata server.
        """
        timestamp = int(time())
        slice_complete_metadata = {
            'timestamp': timestamp,
            'completed_slice': self.slice_counter}
        self.metadata_file.write('SLICE COMPLETE: '
                                  + str(slice_complete_metadata) + '\n')

        if self.send_metadata:
            # Notify remote server that slice has been imaged
            status, exc_str = self.notifications.send_slice_completed(
                self.metadata_project_name, self.stack_name,
                slice_complete_metadata)
            if status == 100:
                self.error_state = Error.metadata_server
                self.pause_acquisition(1)
                self.log('CTRL',
                         'Error sending "slice complete" '
                         'signal to server. ' + exc_str,
                         'error')

    def receive_msg_from_metadata_server(self):
        """Get commands or messages from the metadata server."""
        status, command, msg, exc_str = (
            self.notifications.read_server_message(
                self.metadata_project_name, self.stack_name))
        if status == 100:
            self.error_state = Error.metadata_server
            self.pause_acquisition(1)
            self.log('CTRL: Error during get request '
                     'to server. ' + exc_str,
                     'error')
        elif status == 200:
            if command in ['STOP', 'PAUSE']:
                self.pause_acquisition(1)
                self.log(
                    'CTRL',
                    'Stop signal from metadata server received.')
                if self.use_email_monitoring:
                    # Send notification email
                    msg_subject = ('Stack ' + self.stack_name
                                   + ' PAUSED remotely')
                    success, error_msg = self.notifications.send_email(
                        msg_subject,
                        'Pause command received from metadata server.')
                if success:
                    self.log(
                        'CTRL',
                        'Notification e-mail sent.')
                else:
                    self.log(
                        'CTRL',
                        'ERROR sending notification email: '
                        + error_msg,
                        'error')
                self.main_controls_trigger.transmit('REMOTE STOP')
            if command == 'SHOWMESSAGE':
                # Show message received from metadata server in GUI
                self.main_controls_trigger.transmit('SHOW MSG', msg)
        else:
            self.log(
                'CTRL',
                'Unknown signal from metadata server received.',
                'warning')

    def save_viewport_screenshot(self):
        """Save a screenshot of the current contents of the Viewport window."""
        self.vp_screenshot_filename = os.path.join(
            self.base_dir, 'workspace', 'viewport',
            self.stack_name + '_viewport_' + 's'
            + str(self.slice_counter).zfill(constants.SLICE_DIGITS) + constants.SCREENSHOT_FORMAT)
        self.main_controls_trigger.transmit('GRAB VP SCREENSHOT',
                                            self.vp_screenshot_filename)
        # Allow enough time to grab and save viewport screenshot
        time_out = 0
        while (not os.path.isfile(self.vp_screenshot_filename)
               and time_out < 20):
            sleep(0.1)
            time_out += 1

    def process_heuristic_af_queue(self):
        """Process tiles in self.heuristic_af_queue for the heuristic autofocus.
        This method is called while the cut cycle is carried out. If processing
        takes less time than the cutting cycle, this method will wait for the
        extra time.
        """
        start_time = time()
        for tile_key in self.heuristic_af_queue:
            self.do_heuristic_autofocus(tile_key)
        end_time = time()
        time_elapsed = end_time - start_time
        self.heuristic_af_queue = []
        remaining_cutting_time = self.microtome.full_cut_duration - time_elapsed
        # only wait if not GCIB removal
        if (self.syscfg['device']['microtome'] != '6') and remaining_cutting_time > 0:
            sleep(remaining_cutting_time)

    def acquire_all_overviews(self):
        """Acquire all overview images with image inspection, debris detection,
        and error handling.
        """
        for ov_index in range(self.ovm.number_ov):
            if self.error_state != Error.none or self.pause_state == 1:
                break
            if not self.ovm[ov_index].active:
                self.log(
                    'CTRL',
                    f'OV {ov_index} inactive, skipped.',
                    'warning')
                continue
            if self.ovm[ov_index].slice_active(self.slice_counter):
                ov_accepted = False
                sweep_limit = False
                sweep_counter = 0
                fail_counter = 0

                # ==================== OV acquisition loop =====================
                while (not ov_accepted
                       and not sweep_limit
                       and not self.pause_state == 1
                       and fail_counter < 3):

                    relative_ov_save_path, ov_save_path, ov_accepted, rejected_by_user = (
                        self.acquire_overview(ov_index))

                    if (self.error_state in [Error.grab_incomplete, Error.image_load]
                        and not rejected_by_user):
                        # Image incomplete or cannot be loaded, try again
                        fail_counter += 1
                        if fail_counter < 3:
                            self.log(
                                'CTRL',
                                f'Error {self.error_state} during '
                                'OV acquisition. Trying again.',
                                'error')
                        self.img_inspector.discard_last_ov(ov_index)
                        sleep(1)
                        if fail_counter == 3:
                            self.pause_acquisition(1)
                        else:
                            self.error_state = Error.none
                    elif self.error_state != Error.none:
                        self.pause_acquisition(1)
                        break
                    elif (not ov_accepted
                          and not self.pause_state == 1
                          and (self.use_debris_detection
                          or self.first_ov[ov_index])):
                        # Save image with debris
                        self.save_debris_image(ov_save_path, ov_index,
                                               sweep_counter)
                        self.img_inspector.discard_last_ov(ov_index)
                        # Try to remove debris
                        if self.microtome is not None:
                            if sweep_counter < self.max_number_sweeps:
                                self.remove_debris()
                                sweep_counter += 1
                            elif sweep_counter == self.max_number_sweeps:
                                sweep_limit = True
                # ================== OV acquisition loop end ===================

                cycle_time_diff = (
                    self.sem.additional_cycle_time - self.sem.DEFAULT_DELAY)
                if cycle_time_diff > 0.15:
                    self.log(
                        'CTRL',
                        f'Warning: OV {ov_index} cycle time was '
                        f'{cycle_time_diff:.2f} s longer than '
                        'expected.',
                        'warning')

                if (not ov_accepted
                        and self.error_state == Error.none
                        and not self.pause_state == 1):
                    if not self.continue_after_max_sweeps:
                        # Pause if maximum number of sweeps are reached
                        self.pause_acquisition(1)
                        self.error_state = Error.sweeps_max
                        self.log(
                            'CTRL',
                            'Max. number of sweeps reached.')
                    else:
                        # If user has set continue_after_max_sweeps to True
                        # continue acquisition, but let user know.
                        ov_accepted = True
                        self.log(
                            'CTRL',
                            'CTRL: Max. number of sweeps reached, '
                            'but continuing as specified.')

                self.first_ov[ov_index] = False

                if ov_accepted:
                    # Write overview's name and position into imagelist_ov
                    self.register_accepted_ov(relative_ov_save_path, ov_index)
                    # Write stats and reslice to disk. If this does not work,
                    # show a warning in the log, but don't pause the acquisition
                    success, error_msg = (
                        self.img_inspector.save_ov_stats(
                            self.base_dir, ov_index,
                            self.slice_counter))
                    if not success:
                        self.log(
                            'CTRL',
                            'Warning: Could not save OV mean/SD to disk: '
                            + error_msg,
                            'error')
                    success, error_msg = (
                        self.img_inspector.save_ov_reslice(
                            self.base_dir, ov_index))
                    if not success:
                        self.log(
                            'CTRL',
                            'Warning: Could not save OV reslice to disk: '
                            + error_msg,
                            'error')
                    # Mirror the acquired overview
                    if self.use_mirror_drive:
                        self.mirror_files([ov_save_path])
                if sweep_counter > 0:
                    self.add_to_incident_log(
                        'Debris, ' + str(sweep_counter) + ' sweep(s)')
            else:
                self.log(
                    'CTRL',
                    f'Skip OV {ov_index} (intervallic acquisition)')

    def acquire_overview(self, ov_index, move_required=True):
        """Acquire an overview image with error handling and image inspection"""
        move_success = True
        ov_save_path = None
        ov_accepted = False
        rejected_by_user = False
        check_ov_acceptance = utils.str_to_bool(self.cfg['overviews']['check_acceptance'])

        ov_stage_position = self.ovm[ov_index].centre_sx_sy
        # Move to OV stage coordinates if required (this method can be called
        # with move_required=False if the stage is already at the OV position.)
        if move_required:
            self.log(
                'STAGE',
                f'Moving to OV {ov_index} position.')
            self.stage.move_to_xy(ov_stage_position)
            if self.stage.error_state != Error.none:
                self.log(
                    'STAGE',
                    'Problem with XY move (error '
                    f'{self.stage.error_state}). Trying again.',
                    'error')
                # Update incident log in Viewport with warning message
                self.add_to_incident_log(
                    f'WARNING (XY move to OV{ov_index}, '
                    f'error {self.stage.error_state})')
                # Try again
                self.stage.reset_error_state()
                sleep(2)
                self.stage.move_to_xy(ov_stage_position)
                self.error_state = self.stage.error_state
                if self.error_state != Error.none:
                    self.log(
                        'STAGE',
                        'Failed to move to OV position.',
                        'error')
                    self.pause_acquisition(1)
                    self.stage.reset_error_state()
                    move_success = False
                else:
                    # Show new stage coordinates in GUI
                    self.main_controls_trigger.transmit('UPDATE XY')
        if move_success:
            # Set specified OV frame settings
            self.sem.apply_frame_settings(
                self.ovm[ov_index].frame_size_selector,
                self.ovm[ov_index].pixel_size,
                self.ovm[ov_index].dwell_time)
            
            # Set image bit depth for current overview
            self.sem.set_bit_depth(self.ovm[ov_index].bit_depth_selector)
            
            # Use individual OV focus parameters if available
            # (if wd == 0, use current)
            ov_wd = self.ovm[ov_index].wd_stig_xy[0]
            if ov_wd > 0:
                self.sem.set_wd(ov_wd)
                stig_x, stig_y = self.ovm[ov_index].wd_stig_xy[1:3]
                self.sem.set_stig_xy(stig_x, stig_y)
                self.log(
                    'SEM',
                    'Using specified '
                    + utils.format_wd_stig(ov_wd, stig_x, stig_y))

            # Path and filename of overview image to be acquired
            relative_ov_save_path = utils.ov_relative_save_path(self.stack_name, ov_index, self.slice_counter)
            ov_save_path = os.path.join(self.base_dir, relative_ov_save_path)

            self.log(
                'SEM',
                'Acquiring OV at '
                f'X:{ov_stage_position[0]:.3f}, '
                f'Y:{ov_stage_position[1]:.3f}')

            # Indicate the overview being acquired in the viewport
            self.main_controls_trigger.transmit('ACQ IND OV', ov_index)
            # Acquire the image
            self.sem.acquire_frame(ov_save_path, self.stage)
            # Remove indicator colour
            self.main_controls_trigger.transmit('ACQ IND OV', ov_index)

            # Check if OV image file exists and show image in Viewport
            if os.path.isfile(ov_save_path):

                # Inspect the acquired image
                (ov_img, mean, stddev, sharpness,
                 range_test_passed,
                 load_error, load_exception, grab_incomplete) = (
                    self.img_inspector.process_ov(ov_save_path,
                                                  ov_index,
                                                  self.slice_counter))
                # Show OV in viewport and display mean and stddev
                # if no load error
                if not load_error:
                    self.log(
                        'CTRL',
                        f'OV: M:{mean:.2f}, '
                        f'SD:{stddev:.2f}')
                    # Save the acquired image in the workspace folder
                    workspace_save_path = os.path.join(self.base_dir, 'workspace',
                                                       utils.get_ov_filename('', ov_index))
                    imwrite(workspace_save_path, ov_img, npyramid_add=DEFAULT_PYRAMID_LEVELS)
                    # Update the vp_file_path in the overview manager,
                    # thereby loading the overview as a QPixmap for display
                    # in the Viewport.
                    self.ovm[ov_index].vp_file_path = workspace_save_path
                    # Signal to update viewport
                    self.main_controls_trigger.transmit('DRAW VP')
                if load_error:
                    self.error_state = Error.image_load
                    ov_accepted = False
                    # Don't pause yet, try again in OV acquisition loop.
                elif grab_incomplete and check_ov_acceptance:
                    self.error_state = Error.grab_incomplete
                    ov_accepted = False
                    # Don't pause yet, try again in OV acquisition loop.
                elif self.monitor_images and not range_test_passed and check_ov_acceptance:
                    ov_accepted = False
                    self.error_state = Error.overview_image    # OV image error
                    self.pause_acquisition(1)
                    self.log(
                        'CTRL',
                        'OV outside of mean/stddev limits.',
                        'error')
                else:
                    # OV has passed all tests, but now check for debris
                    ov_accepted = True
                    # do not check if using GCIB
                    if self.first_ov[ov_index] and not self.syscfg['device']['microtome'] == '6':
                        self.main_controls_trigger.transmit(
                            'ASK DEBRIS FIRST OV', ov_index)
                        # The command above causes a message box to be displayed
                        # in Main Controls. The user is asked if the first
                        # overview image acquired is clean and of good quality.
                        # user_reply (None by default) is updated when a
                        # response is received:
                        # "Image is fine" button clicked:    0
                        # "There is debris" button clicked:  1
                        # "Abort" button clicked:            2
                        while self.user_reply is None:
                            sleep(0.1)
                        ov_accepted = (self.user_reply == 0)
                        if self.user_reply == 2:
                            self.pause_acquisition(1)
                        self.user_reply = None

                    elif self.use_debris_detection:
                        # Detect potential debris
                        debris_detected, msg = self.img_inspector.detect_debris(
                            ov_index)
                        self.log('CTRL', msg)
                        if debris_detected:
                            ov_accepted = False
                            # If 'Ask User' mode is active, ask user to
                            # confirm that debris was detected correctly.
                            if self.ask_user_mode:
                                self.main_controls_trigger.transmit(
                                    'ASK DEBRIS CONFIRMATION', ov_index)
                                while self.user_reply is None:
                                    sleep(0.1)
                                # user_reply (None by default) is updated when a
                                # response is received:
                                # "Yes, there is debris" button clicked:  0
                                # "No debris, continue" button clicked:   1
                                # "Abort" button clicked:                 2
                                ov_accepted = (self.user_reply == 1)
                                if self.user_reply == 2:
                                    self.pause_acquisition(1)
                                self.user_reply = None
            else:
                self.log(
                    'SEM',
                    'OV acquisition failure.',
                    'error')
                self.error_state = Error.grab_image
                self.pause_acquisition(1)
                ov_accepted = False

        # Check for "Ask User" override
        if self.ask_user_mode and self.error_state in [Error.grab_incomplete, Error.overview_image]:
            self.main_controls_trigger.transmit(
                'ASK IMAGE ERROR OVERRIDE')
            while self.user_reply is None:
                sleep(0.1)
            if self.user_reply == QMessageBox.Yes:
                # Proceed anyway, reset error state and accept OV
                self.reset_error_state()
                ov_accepted = True
            else:
                rejected_by_user = True
            self.user_reply = None

        return relative_ov_save_path, ov_save_path, ov_accepted, rejected_by_user

    def remove_debris(self):
        """Try to remove detected debris by sweeping the surface. Microtome must
        be active for this function.
        """
        self.log(
            'KNIFE',
            'Sweeping to remove debris.')
        self.microtome.do_sweep(self.stage_z_position)
        if self.microtome.error_state != Error.none:
            self.microtome.reset_error_state()
            self.log(
                'KNIFE',
                'Problem during sweep. Trying again.',
                'error')
            self.add_to_incident_log('WARNING (Problem during sweep)')
            # Trying again after 3 sec
            sleep(3)
            self.microtome.do_sweep(self.stage_z_position)
            # Check if there was again an error during sweeping
            if self.microtome.error_state != Error.none:
                self.microtome.reset_error_state()
                self.error_state = Error.sweeping
                self.pause_acquisition(1)
                self.log(
                    'KNIFE',
                    'Error during second sweep attempt.',
                    'error')

    def save_debris_image(self, ov_file_name, ov_index, sweep_counter):
        debris_save_path = utils.ov_debris_save_path(
            self.base_dir, self.stack_name, ov_index, self.slice_counter,
            sweep_counter)
        # Copy current ov_file to folder 'debris'
        try:
            shutil.copy(ov_file_name, debris_save_path)
        except Exception as e:
            self.log(
                'CTRL',
                f'Warning: Unable to save rejected OV image, {e}',
                'error')
            self.add_to_incident_log(
                'WARNING: Unable to save rejected OV image.')
        if self.use_mirror_drive:
            self.mirror_files([debris_save_path])

    def acquire_all_grids(self):
        """Acquire all grids that are active, with error handling."""

        # Use (SEM) autofocus/autostig (method 0) on this slice for the
        # grid acquisition depending on whether MagC mode is active, and
        # on the slice number and current autofocus settings.
        # Perform mapfost also prior to first removal.
        if self.gm.array_mode:
            self.autofocus_stig_current_slice = True, True
        else:
            self.autofocus_stig_current_slice = (
                self.autofocus.current_slice_active(self.slice_counter))

        # For heuristic autofocus (method 1), set the deltas for this slice
        # to focus slightly up (smaller working distance for even slice
        # counter) or down (larger working distance for odd slice counter).
        if self.use_autofocus and self.autofocus.method == 1:
            sign = 1 if self.slice_counter % 2 else -1
            self.wd_delta = sign * self.autofocus.wd_delta
            self.stig_x_delta = sign * self.autofocus.stig_x_delta
            self.stig_y_delta = sign * self.autofocus.stig_y_delta
            self.log('CTRL', 'Heuristic autofocus active.')
            self.log(
                'CTRL',
                f'DELTA_WD: {(self.wd_delta * 1000):+.4f}, '
                f'DELTA_STIG_X: {self.stig_x_delta:+.2f}, '
                f'DELTA_STIG_Y: {self.stig_x_delta:+.2f}')
        # fit a plane for
        if self.autofocus.tracking_mode == 3:  # global aberration gradient
            for grid_index, grid in enumerate(self.gm):
                if self.error_state != Error.none or self.pause_state == 1:
                    break
                self.do_autofocus_before_grid_acq(grid_index)
            self.gm.fit_apply_aberration_gradient()
        # For Automated Focus/Stigmator series (method 4), apply the WD/Stig deltas
        self.afss_handle_series()
        for grid_index, grid in enumerate(self.gm):
            grid_label = grid.get_label(grid_index)
            self.grid_current_index = grid_index
            self.grid_current_label = grid_label
            if self.error_state != Error.none or self.pause_state == 1:
                break
            if not grid.active:
                self.log(
                    'CTRL',
                    f'{grid_label} inactive, skipped.')
                continue
            if grid.slice_active(self.slice_counter):
                num_active_tiles = grid.number_active_tiles()
                self.log('CTRL',
                               f'{grid_label}, '
                               f'number of active tiles: '
                               f'{num_active_tiles}')

                # In Array mode, use the grid index for autostig delay
                if self.gm.array_mode:
                    self.autofocus_stig_current_slice = (
                        self.autofocus_stig_current_slice[0],
                        (grid_index % self.autofocus.autostig_delay == 0))

                if num_active_tiles == 0:
                    self.log('CTRL', f'{grid_label} has no active tiles, skipped.')
                    # Count as acquired, so that an interruption in this grid is cleared on resuming
                    if self.acq_interrupted and self.acq_interrupted_at[0] == grid_index:
                        self.tiles_acquired = []
                    if grid_index not in self.grids_acquired:
                        self.grids_acquired.append(grid_index)
                elif self.pause_state != 1 and self.error_state == Error.none:
                    if grid_index in self.grids_acquired:
                        self.log(
                            'CTRL',
                            f'{grid_label} already acquired. '
                            f'Skipping.')
                    else:
                        # Do autofocus on non-active tiles before grid acq
                        if (
                            self.use_autofocus
                            and self.autofocus.method in [0, 3]  # zeiss or mapfost
                            and (
                                self.autofocus_stig_current_slice[0]
                                or self.autofocus_stig_current_slice[1]
                            )
                            and self.autofocus.tracking_mode != 3  # in that case these tiles have been visited already
                        ):
                            self.do_autofocus_before_grid_acq(grid_index)
                        # Adjust working distances and stigmation parameters
                        # for this grid with autofocus corrections
                        self.do_autofocus_adjustments(grid_index)
                        # Now acquire the grid (only active tiles, with
                        # image inspection and error handling, and with
                        # autofocus on reference tiles)
                        self.acquire_grid(grid_index, overwrite=self.gm.array_mode)

            else:
                self.log(
                    'CTRL',
                    f'Skip {grid_label} (intervallic acquisition)')

            if (self.gm.array_mode
                and len(self.grids_acquired) >= grid.number_active_tiles()
            ):
                self.stack_completed = True

        # Reset the interruption point (from the previous run) if the affected
        # grid was acquired
        if (self.pause_state != 1
            and self.acq_interrupted
            and self.acq_interrupted_at[0] in self.grids_acquired):
            self.interrupted_at = []
            self.acq_interrupted = False

        # If there was no (new) interuption, reset self.grids_acquired
        if not self.acq_interrupted:
            self.grids_acquired = []

    def set_scan_rotation(self, grid_index):
        if grid_index is not None:
            grid = self.gm[grid_index]
            theta = (360 - grid.rotation) % 360
        else:
            theta = 0
        self.sem.set_scan_rotation(theta)

    def acquire_grid(self, grid_index, overwrite=False):
        """Acquire all active tiles of grid specified by grid_index"""

        # Get current active tiles (using list() to get a copy).
        # If the user changes the active tiles in this grid while the grid
        # is being acquired, the changes will take effect the next time
        # the grid is acquired.
        grid = self.gm[grid_index]
        grid_label = grid.get_label(grid_index)
        active_tiles = list(grid.active_tiles)

        # Focus parameters must be adjusted for each tile individually if focus
        # gradient is active or if autofocus/tracked focus is used with
        # "track all" or "best fit" option.
        # Otherwise wd_default, stig_x_default, and stig_y_default are used.
        adjust_wd_stig = (
            grid.use_wd_gradient
            or (self.use_autofocus and self.autofocus.tracking_mode < 5))
        self.tile_wd, self.tile_stig_x, self.tile_stig_y = 0, 0, 0

        # The grid's acquisition settings will be applied before the first
        # active tile in the grid is acquired. They remain unchanged for
        # all other tiles in the grid (adjust_acq_settings set to False).
        adjust_acq_settings = True

        if self.pause_state == 1:
            return

        msg = f'Starting acquisition of active tiles in {grid_label}'
        self.log(
            'CTRL',
            msg)

        if self.gm.array_mode:
            # for array mode WD/stig is set in acquire_tile()
            # 1. interpolative focus computed before grid acquisition
            # 2. or kept the same from the previous grid if current grid
            # does not have focus points
            adjust_wd_stig = False

            self.cs.vp_centre_dx_dy = grid.centre_dx_dy
            self.main_controls_trigger.transmit('DRAW VP')
            # Update progress bar and slice counter in Main Controls GUI
            self.main_controls_trigger.transmit('UPDATE PROGRESS')
            # Track grid being acquired in Viewport
            self.main_controls_trigger.transmit(
                'ARRAY SET SECTION STATE', 'acquiring', [grid_index]
            )

            # # the acq parameters stay the same across grids in array mode
            # # TODO: why is the very first tile acquisition failing?
            # # if this is solved, then this can be removed and
            # # custom grid settings can be used for each grid
            # # TODO: to remove?
            # if grid_index !=0:
            #     adjust_acq_settings = False

        if self.acq_interrupted:
            # Remove tiles that are no longer active from
            # tiles_acquired list
            acq_tmp = list(self.tiles_acquired)
            for tile in acq_tmp:
                if tile not in active_tiles:
                    self.tiles_acquired.remove(tile)

        # Set WD and stig settings for the current grid
        # and lock the settings unless individual adjustment is required
        if not adjust_wd_stig and not self.gm.array_mode:
            self.set_default_wd_stig()
            self.lock_wd_stig()

        # Enable scan rotation
        self.set_scan_rotation(grid_index)

        # ============= Acquisition loop of all active tiles ===============
        for tile_index in active_tiles:
            fail_counter = 0
            tile_accepted = False
            tile_skipped = False
            tile_id = str(grid_index) + '.' + str(tile_index)

            # Acquire the current tile
            while (
                not tile_accepted
                and not tile_skipped
                and fail_counter < 2
            ):

                (tile_img, relative_save_path, save_path,
                    tile_accepted, tile_skipped, tile_selected,
                    rejected_by_user) = (
                    self.acquire_tile(grid_index, tile_index,
                                      adjust_wd_stig, adjust_acq_settings,
                                      overwrite=overwrite))
                if not tile_skipped:
                    adjust_acq_settings = False

                if (
                    self.error_state in [
                        Error.grab_image,
                        Error.grab_incomplete,
                        Error.frame_frozen,
                        Error.image_load,
                        ]
                    and not rejected_by_user
                ):

                    self.save_rejected_tile(save_path, fail_counter)
                    # Try again
                    fail_counter += 1
                    if fail_counter == 2:
                        # Pause after second failed attempt
                        self.pause_acquisition(1)
                    else:
                        # Remove the file to avoid overwrite error
                        try:
                            os.remove(save_path)
                        except Exception as e:
                            self.log(
                                'CTRL',
                                'Tile image file could not be '
                                f'removed: {e}',
                                'error')
                        # TODO: Try to solve frozen frame problem:
                        # if self.error_state == Error.frame_frozen:
                        #    self.handle_frozen_frame(grid_index)
                        self.log(
                            'SEM',
                            'Trying again to image tile.',
                            'warning')
                        # Reset error state
                        self.error_state = Error.none
                elif self.error_state != Error.none:
                    self.pause_acquisition(1)
                    break
            # End of tile aquisition while loop

            if (
                tile_accepted
                and tile_selected
                and not tile_skipped
            ):
                # Write tile's name and position into imagelist
                self.register_accepted_tile(relative_save_path,
                                            grid_index, tile_index)
                # Save stats and reslice
                success, error_msg = self.img_inspector.save_tile_stats(
                    self.base_dir, grid_index, tile_index,
                    self.slice_counter)
                if not success:
                    self.log(
                        'CTRL',
                        'Warning: Could not save tile mean and SD '
                        f'to disk: {error_msg}',
                        'error')
                success, error_msg = self.img_inspector.save_tile_reslice(
                    self.base_dir, grid_index, grid.array_index, grid.roi_index, tile_index)
                if not success:
                    self.log(
                        'CTRL',
                        'Warning: Could not save tile reslice to '
                        f'disk: {error_msg}',
                        'error')

                # If heuristic autofocus is enabled and tile is selected as
                # a reference tile, prepare tile for processing:
                if (
                    self.use_autofocus
                    and self.autofocus.method==1
                    and grid[tile_index].autofocus_active
                ):

                    tile_key = str(grid_index) + '.' + str(tile_index)
                    self.autofocus.prepare_tile_for_heuristic_af(
                        tile_img, tile_key)
                    self.heuristic_af_queue.append(tile_key)
                    del tile_img

            elif (
                not tile_selected
                and not tile_skipped
                and self.error_state == Error.none
            ):
                self.log(
                    'CTRL',
                    f'Tile {tile_id} was discarded by image '
                    f'inspector.')
                # Delete file
                try:
                    os.remove(save_path)
                except Exception as e:
                    self.log(
                        'CTRL',
                        f'Tile image file could not be deleted: {e}',
                        'error')
            # Save current position if acquisition was paused by user
            # or interrupted by an error.
            if self.pause_state == 1:
                self.set_interruption_point(grid_index, tile_index)
                break
        # ================= End of tile acquisition loop ===================

        cycle_time_diff = (self.sem.additional_cycle_time
                            - self.sem.DEFAULT_DELAY)
        if cycle_time_diff > 0.15:
            self.log(
                'CTRL',
                f'Warning: {grid_label} tile cycle time was '
                f'{cycle_time_diff:.2f} s longer than expected.',
                'warning')

        # Show the average durations for grabbing, inspecting and mirroring
        # tiles in the current grid
        if self.tile_grab_durations and self.tile_inspect_durations:
            self.log(
                'CTRL',
                f'{grid_label}: avg. tile grab duration: '
                f'{mean(self.tile_grab_durations):.1f} s '
                f'(cycle time: {self.sem.current_cycle_time:.1f})')
            self.log(
                'CTRL',
                f'{grid_label}: avg. tile inspect '
                f'duration: {mean(self.tile_inspect_durations):.1f} s')
        if self.use_mirror_drive and self.tile_mirror_durations:
            self.log(
                'CTRL',
                f'{grid_label}: avg. time to copy tile to '
                f'mirror drive: {mean(self.tile_mirror_durations):.1f} s')
        # Clear duration lists for the next grid
        self.tile_grab_durations = []
        self.tile_inspect_durations = []
        self.tile_mirror_durations = []

        # Disable scan rotation
        self.set_scan_rotation(None)

        if len(active_tiles) == len(self.tiles_acquired):
            # Grid is complete, add it to the grids_acquired list
            self.grids_acquired.append(grid_index)
            # Empty the tile list since all tiles were acquired
            self.tiles_acquired = []

            if self.gm.array_mode:
                self.cs.vp_centre_dx_dy = grid.centre_dx_dy
                self.main_controls_trigger.transmit('DRAW VP')
                self.main_controls_trigger.transmit(
                    'ARRAY SET SECTION STATE',
                    'acquired',
                    [grid_index])
        
        # AFSS: reset original WDs of tracked tiles before grid is acquired again
        # Skip if AFSS series has been successfully acquired and will be processed.
        # Also skip if acquisition has been paused (solved already by acq_paused)
        if self.autofocus.afss_active and not self.do_afss_corrections and not self.acq_paused:
            gr_ind = self.autofocus.afss_grid_ind
            for tile_index in self.autofocus.afss_data['ref_tiles']:
                key = f'{gr_ind}.{tile_index}'
                self.gm[gr_ind][tile_index].wd = self.autofocus.afss_wd_stig_orig[key][0][0]
                self.gm[gr_ind][tile_index].stig_xy = self.autofocus.afss_wd_stig_orig[key][1]
                    
                    
    def acquire_tile(self, grid_index, tile_index,
                     adjust_wd_stig=False, adjust_acq_settings=False,
                     overwrite=False):
        """Acquire the specified tile with error handling and inspection.
        If adjust_wd_stig is True, the working distance and stigmation
        parameters will be adjusted for this tile. If adjust_acq_settings
        is True, the pixel size, dwell time and frame size will be adjusted
        according to the settings of the grid at grid_index.
        """
        grid = self.gm[grid_index]
        tile_label = f'{grid.get_label(grid_index)}.{tile_index}'
        tile_img = None  # NumPy array of acquired image (from img_inspector)
        tile_accepted = False  # if True: tile passed img_inspector checks
        tile_selected = False  # if True: tile selected to be saved to disk
        tile_skipped = False   # if True: tile skipped because it was already
                               # acquired or marked as acquired
        rejected_by_user = False   # if True: rejected by user (Ask user mode)

        slice_index = self.slice_counter if not self.gm.array_mode else None
        relative_save_path = utils.tile_relative_save_path(
            self.stack_name, grid_index, grid.array_index, grid.roi_index, tile_index, slice_index)
        save_path = os.path.join(self.base_dir, relative_save_path)

        # If tile is at the interruption point and not in the list
        # self.tiles_acquired, retake it even if the image file already exists.
        retake_img = (
            (self.acq_interrupted_at == [grid_index, tile_index] or overwrite)
            and not (tile_index in self.tiles_acquired))

        # Skip the tile if it is in the interrupted grid and already listed
        # as acquired.
        if (self.acq_interrupted
            and self.acq_interrupted_at[0] == grid_index
            and tile_index in self.tiles_acquired):

            tile_skipped = True
            self.log(
                'CTRL',
                f'Tile {tile_label} already acquired. Skipping.')

        if not tile_skipped:
            if not os.path.isfile(save_path) or retake_img:
                # If current tile has different focus settings from previous
                # tile, adjust working distance and stigmation for this tile
                if adjust_wd_stig:
                    new_wd = (grid[tile_index].wd
                              + self.wd_delta)
                    new_stig_x = (grid[tile_index].stig_xy[0]
                                  + self.stig_x_delta)
                    new_stig_y = (grid[tile_index].stig_xy[1]
                                  + self.stig_y_delta)
                    if any([
                        new_wd != self.tile_wd,
                        new_stig_x != self.tile_stig_x,
                        new_stig_y != self.tile_stig_y,
                            ]):
                        # Adjust and show new parameters in the main log
                        self.sem.set_wd(new_wd)
                        self.sem.set_stig_xy(new_stig_x, new_stig_y)
                        self.log(
                            'SEM',
                            'Adjusted '
                            + utils.format_wd_stig(
                                new_wd, new_stig_x, new_stig_y))
                        self.tile_wd = new_wd
                        self.tile_stig_x = new_stig_x
                        self.tile_stig_y = new_stig_y

                # Read target coordinates for current tile
                stage_x, stage_y = grid[tile_index].sx_sy
                # Move to that position
                self.log(
                    'STAGE',
                    f'Moving to position of Tile {tile_label}')
                self.stage.move_to_xy((stage_x, stage_y))
                # The move function waits for the motor move duration and the
                # specified stage move wait interval.
                # Check if there were microtome problems:
                # If yes, try one more time before pausing acquisition.
                if self.stage.error_state != Error.none:
                    self.log(
                        'STAGE',
                        'Problem with XY move (error '
                        f'{self.stage.error_state}). Trying again.',
                        'error')
                    # Add warning to incident log
                    self.add_to_incident_log(f'WARNING (XY move to {tile_label}, '
                                             f'error {self.stage.error_state})')
                    self.stage.reset_error_state()
                    sleep(2)
                    # Try to move to tile position again
                    self.log(
                        'STAGE',
                        f'Moving to position of Tile {tile_label}')
                    self.stage.move_to_xy((stage_x, stage_y))
                    # Check again if there is an error
                    self.error_state = self.stage.error_state
                    self.stage.reset_error_state()
                    # If yes, pause stack
                    if self.error_state != Error.none:
                        self.log(
                            'STAGE',
                            'XY move failed. Stack will be paused.',
                            'error')
            else:
                # If tile image file already exists and tile not supposed to
                # be reacquired (retake_img == False):
                # Pause because risk of overwriting data!
                self.error_state = Error.file_overwrite
                self.log(
                    'CTRL',
                    f'Tile {tile_label}: Image file already exists!',
                    'warning')

            if self.gm.array_mode:
                # set wd,stig calculated at the beginning of the grid
                new_wd = grid[tile_index].wd
                new_stig_x, new_stig_y = grid[tile_index].stig_xy
                if any([
                    new_wd != self.tile_wd,
                    new_stig_x != self.tile_stig_x,
                    new_stig_y != self.tile_stig_y,
                ]):
                    self.sem.set_wd(new_wd)
                    self.sem.set_stig_xy(new_stig_x, new_stig_y)

        # Proceed if no error has ocurred and tile not skipped:
        if (
            self.error_state == Error.none
            and not tile_skipped
        ):

            # Show updated XY stage coordinates in Main Controls GUI
            self.main_controls_trigger.transmit('UPDATE XY')

            # Call autofocus routine (method 0, SEM) on current tile
            # if enabled and tile selected on this slice
            if (
                self.use_autofocus
                and self.autofocus.method in [0, 3]
                and grid[tile_index].autofocus_active
                and (
                    self.autofocus_stig_current_slice[0]
                    or self.autofocus_stig_current_slice[1]
                )
                and not self.gm.array_mode
            ):
                do_move = False  # already at tile stage position
                self.do_autofocus(*self.autofocus_stig_current_slice,
                                  do_move, grid_index, tile_index)
                # The autofocus routine changes the acquisition settings.
                # They must be restored to the settings for the current grid.
                adjust_acq_settings = True
                # For tracking mode 0: Adjust wd/stig of other tiles
                if (
                    self.error_state == Error.none
                    and self.autofocus.tracking_mode == 0
                ):
                    self.autofocus.approximate_wd_stig_in_grid(grid_index)
                    self.main_controls_trigger.transmit('DRAW VP')

            if adjust_acq_settings:
                # Switch to specified acquisition settings of the current grid
                self.sem.apply_frame_settings(
                    grid.frame_size_selector,
                    grid.pixel_size,
                    grid.dwell_time)

                # Set image bit depth for current grid
                self.sem.set_bit_depth(grid.bit_depth_selector)

                # Delay necessary for Gemini? (change of mag)
                sleep(0.2)
                # Lock magnification: If user accidentally changes the mag
                # during the grid acquisition, SBEMimage will detect and
                # undo the change.
                self.lock_mag()

            if self.error_state not in [
                Error.autofocus_smartsem,
                Error.autofocus_heuristic,
                Error.wd_stig_difference,
                Error.autofocus_afss,
            ]:
                # Check mag if locked
                if self.mag_locked:
                    self.check_locked_mag()
                # Check focus if locked
                if self.wd_stig_locked:
                    self.check_locked_wd_stig()

            # After all preliminary checks complete, now acquire the frame!
            # (Even if error has been detected. May be helpful.)
            self.log(
                'SEM',
                f'Acquiring tile at'
                f' X:{stage_x:.3f},'
                f' Y:{stage_y:.3f}')
            # Indicate current tile in Viewport
            self.main_controls_trigger.transmit(
                'ACQ IND TILE', grid_index, tile_index)
            start_time = time()
            # Acquire the frame
            self.sem.acquire_frame(save_path, self.stage)
            # Time how long it takes to acquire the frame. Display a warning in
            # the log if the overhead is larger than 1.5 seconds.
            end_time = time()
            grab_duration = end_time - start_time
            self.tile_grab_durations.append(grab_duration)
            grab_overhead = grab_duration - self.sem.current_cycle_time
            if grab_overhead > 1.5:
                self.log(
                    'SEM',
                    'Warning: Grab overhead too large '
                    f'({grab_overhead:.1f} s).',
                    'error')
            # Remove indication in Viewport
            self.main_controls_trigger.transmit(
                'ACQ IND TILE', grid_index, tile_index)

            # Copy image file to the mirror drive
            if self.use_mirror_drive:
                start_time = time()
                self.mirror_files([save_path])
                # Time how long it takes to copy the file. Add a warning if
                # it took longer than 1.5 seconds.
                end_time = time()
                mirror_duration = end_time - start_time
                self.tile_mirror_durations.append(mirror_duration)
                if mirror_duration > 1.5:
                    self.log(
                        'CTRL',
                        'Warning: Copying tile to mirror drive took too '
                        f'long ({mirror_duration:.1f} s).',
                        'warning')

            # Check if image was saved and process it
            if os.path.isfile(save_path):

                # Identify appropriate image mask for quality monitor
                mask = None
                masking = False
                for mask_key, mask_size in self.gm.tile_sizes.items():
                    if mask_size == self.gm[grid_index].frame_size:
                        mask = self.img_masks[mask_key]
                        masking = True
                        break

                start_time = time()
                (tile_img, mean, stddev, sharpness,
                 range_test_passed, slice_by_slice_test_passed, tile_selected,
                 load_error, load_exception, grab_incomplete, frozen_frame_error) = (
                    self.img_inspector.process_tile(save_path,
                                                    grid_index,
                                                    tile_index,
                                                    self.slice_counter, 
                                                    mask,
                                                    masking)
                )
                # Time the duration of process_tile()
                end_time = time()
                inspect_duration = end_time - start_time
                self.tile_inspect_durations.append(inspect_duration)
                if inspect_duration > 1.5:
                    self.log(
                        'CTRL',
                        'Warning: Inspecting tile took too '
                        f'long ({inspect_duration:.1f} s).',
                        'warning')

                if not load_error:
                    # Assume tile_accepted, check against various errors below
                    tile_accepted = True
                    self.log('CTRL',
                             f'Tile {tile_label}: '
                             f'M:{mean:.2f}, '
                             f'SD:{stddev:.2f}')
                    # New preview available, show it (if tile previews active)
                    self.main_controls_trigger.transmit('DRAW VP')

                    if self.error_state in [
                        Error.autofocus_smartsem,
                        Error.autofocus_heuristic,
                        Error.wd_stig_difference,
                        Error.autofocus_afss,
                    ]:
                        # Don't accept tile if autofocus error has ocurred
                        tile_accepted = False
                    else:
                        # Check for frozen or incomplete frames
                        if frozen_frame_error:
                            tile_accepted = False
                            self.error_state = Error.frame_frozen
                            self.log(
                                'SEM',
                                f'Tile {tile_label}'
                                ': SmartSEM frozen frame error!',
                                'error')
                        elif grab_incomplete:
                            tile_accepted = False
                            self.error_state = Error.grab_incomplete
                            self.log(
                                'SEM',
                                f'Tile {tile_label}'
                                ': SmartSEM grab incomplete error!',
                                'error')
                        elif self.monitor_images:
                            # Two additional checks if 'image monitoring'
                            # option is active
                            if not range_test_passed:
                                tile_accepted = False
                                self.error_state = Error.tile_image_range
                                self.log(
                                    'CTRL',
                                    'Tile outside of permitted mean/SD '
                                    'range!',
                                    'error')
                            elif (
                                slice_by_slice_test_passed is not None
                                and not slice_by_slice_test_passed
                            ):
                                tile_accepted = False
                                self.error_state = Error.tile_image_compare
                                self.log(
                                    'CTRL',
                                    'Tile above mean/SD slice-by-slice '
                                    'thresholds.',
                                    'error')

                    # AFSS: Add sharpness value of the current tile-image to the correction series
                    tile_id = f'{grid_index}.{tile_index}'
                    af = self.autofocus

                    if tile_accepted and tile_index in af.afss_data['ref_tiles'] and af.afss_active:
                        if tile_id not in af.afss_wd_stig_corr:
                            af.afss_wd_stig_corr[tile_id] = {}

                        entry = {
                            self.slice_counter: [
                                [self.gm[grid_index][tile_index].wd, 0],
                                self.gm[grid_index][tile_index].stig_xy,
                                sharpness,
                                save_path,
                                stddev
                            ]
                        }
                        af.afss_wd_stig_corr[tile_id].update(entry)
                else:
                    # Tile image file could not be loaded
                    self.log(
                        'CTRL',
                        'Error: Failed to load tile '
                        'image file.',
                        'error')
                    self.error_state = Error.image_load
            else:
                # File was not saved
                self.log(
                    'SEM',
                    'Tile image acquisition failure.',
                    'error')
                self.error_state = Error.grab_image

        # Check for "Ask User" override
        if (
            self.ask_user_mode
            and self.error_state in [
                Error.grab_incomplete,
                Error.frame_frozen,
                Error.tile_image_range,
                Error.tile_image_compare
            ]
        ):
            self.main_controls_trigger.transmit('ASK IMAGE ERROR OVERRIDE')
            while self.user_reply is None:
                sleep(0.1)
            if self.user_reply == QMessageBox.Yes:
                # Follow user's request, reset error state and accept tile
                self.error_state = Error.none
                tile_accepted = True
            else:
                rejected_by_user = True
            self.user_reply = None

        return (tile_img, relative_save_path, save_path,
                tile_accepted, tile_skipped, tile_selected, rejected_by_user)

    def register_accepted_tile(self, relative_save_path,
                               grid_index, tile_index):
        """Register the tile image in the image list file and the metadata
        file. Send metadata to remote server.
        """
        grid = self.gm[grid_index]
        timestamp = int(time())
        tile_id = utils.tile_id(grid_index, tile_index,
                                self.slice_counter)
        global_x, global_y = (
            self.gm.tile_position_for_registration(
                grid_index, tile_index))
        global_z = int(self.total_z_diff * 1000)
        tileinfo_str = (f'{relative_save_path};'
                        f'{global_x};'
                        f'{global_y};'
                        f'{global_z};'
                        f'{self.slice_counter}\n')
        self.imagelist_file.write(tileinfo_str)
        # Write the same information to the imagelist on the mirror drive
        if self.use_mirror_drive:
            self.mirror_imagelist_file.write(tileinfo_str)
        self.tiles_acquired.append(tile_index)
        tile_width, tile_height = grid.frame_size
        tile_metadata = {
            'tileid': tile_id,
            'timestamp': timestamp,
            'filename': relative_save_path.replace('\\', '/'),
            'tile_width': tile_width,
            'tile_height': tile_height,
            'wd_stig_xy': [grid[tile_index].wd,
                           *grid[tile_index].stig_xy],
            'glob_x': global_x,
            'glob_y': global_y,
            'glob_z': global_z,
            'slice_counter': self.slice_counter}
        self.metadata_file.write('TILE: ' + str(tile_metadata) + '\n')
        # Server notification
        if self.send_metadata:
            status, exc_str = self.notifications.send_tile_metadata(
                self.metadata_project_name, self.stack_name, tile_metadata)
            if status == 100:
                self.error_state = Error.metadata_server
                self.pause_acquisition(1)
                self.log('CTRL',
                         'Error sending tile metadata '
                         f'to server. {exc_str}',
                         'error')

    def register_accepted_ov(self, relative_save_path, ov_index):
        """Register the overview image in the overview image list file and the metadata
        file. Send metadata to remote server.
        """
        timestamp = int(time())
        ov_id = utils.overview_id(ov_index, self.slice_counter)
        global_x, global_y = (self.ovm.overview_position_for_registration(ov_index))
        global_z = int(self.total_z_diff * 1000)
        overviewinfo_str = (f'{relative_save_path};'
                            f'{global_x};'
                            f'{global_y};'
                            f'{global_z};'
                            f'{self.slice_counter}\n')
        self.imagelist_ov_file.write(overviewinfo_str)
        # Write the same information to the ov_imagelist on the mirror drive
        if self.use_mirror_drive:
            self.mirror_imagelist_ov_file.write(overviewinfo_str)
        ov_width, ov_height = self.ovm[ov_index].frame_size
        ov_metadata = {
            'ov_id': ov_id,
            'timestamp': timestamp,
            'filename': relative_save_path.replace('\\', '/'),
            'ov_width': ov_width,
            'ov_height': ov_height,
            'wd_stig_xy': self.ovm[ov_index].wd_stig_xy,
            'glob_x': global_x,
            'glob_y': global_y,
            'glob_z': global_z,
            'slice_counter': self.slice_counter}
        self.metadata_file.write('OVERVIEW: ' + str(ov_metadata) + '\n')
        # Server notification
        if self.send_metadata:
            status, exc_str = self.notifications.send_ov_metadata(
                self.metadata_project_name, self.stack_name, ov_metadata)
            if status == 100:
                self.error_state = Error.metadata_server
                self.pause_acquisition(1)
                self.log('CTRL',
                         'Error sending overview metadata '
                         f'to server. {exc_str}',
                         'error')

    def save_rejected_tile(self, tile_save_path, fail_counter):
        """Save rejected tile image in the 'rejected' subfolder."""
        filename = (utils.get_image_file_title(tile_save_path)
                    + '_' + str(fail_counter)
                    + constants.GRIDTILE_IMAGE_FORMAT)
        rejected_tile_save_path = os.path.join(self.base_dir, 'tiles', 'rejected', filename)
        # Copy tile to folder 'rejected'
        try:
            shutil.copy(tile_save_path, rejected_tile_save_path)
        except Exception as e:
            self.log(
                'CTRL',
                f'Warning: Unable to save rejected tile image, {e}',
                'error')
        if self.use_mirror_drive:
            self.mirror_files([rejected_tile_save_path])

    def handle_frozen_frame(self, grid_index):
        """Workaround for when a frame in the grid specified by grid_index is
        frozen in SmartSEM and no further frames can be acquired ('frozen frame
        error'): Try to 'unfreeze' by switching to a different store resolution
        and then back to the grid's original store resolution.

        TODO: This is currently not in use because rather than continue at the
        tile where the frozen frame error was detected, SBEMimage should try to
        continue from the *previous* tile (because that tile is likely
        corrupted.) This needs changes in the acquisition loop.
        """
        target_store_res = self.gm[grid_index].frame_size_selector
        if target_store_res == 0:
            self.sem.set_frame_size(1)
        else:
            self.sem.set_frame_size(0)
        sleep(1)
        # Back to previous store resolution:
        self.sem.set_frame_size(target_store_res)

    def do_autofocus_position(self, position, grid_index, id_focus):
        """Run SmartSEM autofocus at given position"""
        grid = self.gm[grid_index]
        grid_label = grid.get_label(grid_index)
        do_focus, do_stig = self.autofocus_stig_current_slice
        move_msg = (
            "STAGE-Array",
            f"Moving to {position} for AFAS of {grid_label} at focus point {id_focus}",
        )
        self.log(*move_msg)
        self.stage.move_to_xy(position)
        if self.stage.error_state != Error.none:
            self.stage.reset_error_state()
            self.log('STAGE', 'Problem with XY move. Trying again.')
            self.add_to_incident_log('WARNING (Problem with XY stage move)')
            sleep(2)
            # Try to move to tile position again
            self.log(*move_msg)
            self.stage.move_to_xy(position)
            # Check again if there is an error
            self.error_state = self.stage.error_state
            self.stage.reset_error_state()
            # If yes, pause stack
            if self.error_state != Error.none:
                self.log("STAGE-Array", "XY move for autofocus failed.")

        if self.error_state != Error.none:
            return None
        self.main_controls_trigger.transmit('DRAW VP') # show that the stage moved
        if do_focus and do_stig:
            af_type = '(focus+stig)'
        elif do_focus:
            af_type = '(focus only)'
        elif do_stig:
            af_type = '(stig only)'

        if self.autofocus.method == 0:
            self.log(
                'SEM-Array',
                f'Running SmartSEM AF procedure {af_type} for {grid_label}'
            )
            autofocus_msg = 'SEM', self.autofocus.run_sem_af(do_focus, do_stig)
        else:
            autofocus_msg = 'CTRL', 'ERROR: Only SEM autofocus is supported in array mode.'

        self.log(*autofocus_msg)
        if 'ERROR' in autofocus_msg[1]:
            self.error_state = Error.autofocus_smartsem
            return None
        else:
            wd = self.sem.get_wd()
            sx, sy = list(self.sem.get_stig_xy())
            self.log(
                "SEM",
                f"Result of {af_type.lstrip('(').rstrip(')')}: \nWD: {wd*1000:.4f}\n StigX: {sx}\nStigY: {sy}",
            )
            # Show updated WD label(s) in Viewport
            self.main_controls_trigger.transmit('DRAW VP')
            return wd, sx, sy

    def do_autofocus(self, do_focus, do_stig, do_move, grid_index, tile_index):
        """Run SEM autofocus at current stage position if do_move == False,
        otherwise move to grid_index.tile_index position beforehand.
        """
        grid = self.gm[grid_index]
        grid_label = grid.get_label(grid_index)
        if do_move:
            # Read target coordinates for specified tile
            stage_x, stage_y = grid[tile_index].sx_sy
            # Move to that position
            self.log(
                'STAGE',
                'Moving to position of tile '
                f'{grid_label}.{tile_index}'
                ' for autofocus')
            self.stage.move_to_xy((stage_x, stage_y))
            if self.stage.error_state != Error.none:
                self.stage.reset_error_state()
                self.log(
                    'STAGE',
                    'Problem with XY move. Trying again.',
                    'error')
                self.add_to_incident_log('WARNING (Problem with XY stage move)')
                sleep(2)
                # Try to move to tile position again
                self.log(
                    'STAGE',
                    'Moving to position of tile '
                    f'{grid_label}.{tile_index}')
                self.stage.move_to_xy((stage_x, stage_y))
                # Check again if there is an error
                self.error_state = self.stage.error_state
                self.stage.reset_error_state()
                # If yes, pause stack
                if self.error_state != Error.none:
                    self.log(
                        'STAGE',
                        'XY move for autofocus failed.',
                        'error')
        if self.error_state != Error.none or not (do_focus or do_stig):
            return
        if do_focus and do_stig:
            af_type = '(focus+stig)'
        elif do_focus:
            af_type = '(focus only)'
        elif do_stig:
            af_type = '(stig only)'
        wd = self.sem.get_wd()
        sx, sy = self.sem.get_stig_xy()
        # added to adjust WD and stig values to tiles which are just used for autofocus!
        tile_wd = grid[tile_index].wd
        tile_stig_x = grid[tile_index].stig_xy[0]
        tile_stig_y = grid[tile_index].stig_xy[1]
        if (tile_wd != wd) or (tile_stig_x != sx) or (tile_stig_y != sy):
            self.sem.set_wd(tile_wd)
            self.sem.set_stig_xy(tile_stig_x, tile_stig_y)
        # TODO: Use enum for method:
        if self.autofocus.method == 0:
            self.log('SEM',
                     'Running SEM AF procedure '
                     f'{af_type} for tile '
                     f'{grid_label}.{tile_index}')
            autofocus_msg = 'SEM', self.autofocus.run_sem_af(do_focus, do_stig)
        elif self.autofocus.method == 3:
            msg = f'Running MAPFoSt AF procedure for tile {grid_index}.{tile_index} with initial WD/STIG_X/Y: ' \
                  f'{tile_wd*1000:.4f}, {tile_stig_x:.4f}, {tile_stig_y:.4f}'
            self.log('SEM', msg)
            autofocus_msg = self.autofocus.run_mapfost_af(aberr_mode_bools=[1, do_stig, do_stig],
                                                          pixel_size=self.autofocus.pixel_size,
                                                          large_aberrations=self.autofocus.mapfost_large_aberrations,
                                                          max_wd_stigx_stigy = [self.autofocus.max_wd_diff*10**6,
                                                                                self.autofocus.max_stig_x_diff,
                                                                                self.autofocus.max_stig_y_diff])
        else:
            self.error_state = Error.autofocus_smartsem  # TODO: check if that code makes sense here
            return
        if self.autofocus.method != 3:
            utils.log_info(*autofocus_msg)
        else:
            utils.log_info(autofocus_msg)
        self.add_to_main_log(autofocus_msg[0] + ': ' + autofocus_msg[1])
        if 'ERROR' in autofocus_msg[1]:
            self.error_state = Error.autofocus_smartsem
        elif not self.autofocus.wd_stig_diff_below_max(tile_wd, tile_stig_x, tile_stig_y):
            msg = (f'Autofocus for tile {grid_index}.{tile_index} out of range with new values: {self.sem.get_wd()*1000} (WD), '
                   f'{self.sem.get_stig_xy()} (stig_xy).')
            self.log('STAGE', msg, 'error')
            self.add_to_incident_log(msg)
            self.error_state = Error.wd_stig_difference
        else:
            # Save settings for specified tile
            grid[tile_index].wd = self.sem.get_wd()
            grid[tile_index].stig_xy = list(
                self.sem.get_stig_xy())
            msg = f'Finished autofocus procedure for tile {grid_index}.{tile_index} with final WD/STIG_X/Y: ' \
                  f'{grid[tile_index].wd*1000:.4f}, {grid[tile_index].stig_xy[0]:.4f},' \
                  f' {grid[tile_index].stig_xy[1]:.4f}'
            self.log('SEM', msg)
            # Show updated WD label(s) in Viewport
            self.main_controls_trigger.transmit('DRAW VP')

    def log(self, header, msg, msg_type='info'):
        if msg_type == 'error':
            utils.log_error(header, msg)
        elif msg_type == 'warning':
            utils.log_warning(header, msg)
        else:
            utils.log_info(header, msg)
        if self.main_log_file and not self.main_log_file.closed:
            self.add_to_main_log(f'{header}: {msg}')

    def do_autofocus_before_grid_acq(self, grid_index):
        """If non-active tiles are selected for the SEM autofocus, call the
        autofocus on them one by one before the grid acquisition starts.
        """
        grid = self.gm[grid_index]
        if self.gm.array_mode:
            return self.array_do_autofocus_before_grid_acq(grid_index)
        autofocus_ref_tiles = grid.autofocus_ref_tiles()
        active_tiles = grid.active_tiles
        # Perform SEM autofocus for non-active autofocus tiles
        for tile_index in autofocus_ref_tiles:
            if tile_index not in active_tiles:
                do_move = True
                self.do_autofocus(
                    *self.autofocus_stig_current_slice,
                    do_move, grid_index, tile_index)
                if self.error_state != Error.none or self.pause_state == 1:
                    # Immediately pause and save interruption info
                    self.pause_acquisition(1)
                    self.set_interruption_point(grid_index, tile_index)
                    break

    def array_do_autofocus_before_grid_acq(self, grid_index):
        """
        Perform AF/AS at focus positions for the grid
        Adds AFAS_Results to the grid
        AFAS_results: list[
            [xy, (wd, sx, sy)]
        ]
        """
        grid = self.gm[grid_index]
        grid_label = grid.get_label(grid_index)
        focus_positions = self.gm.array_autofocus_points(grid_index)
        AFAS_results = [] # results for each focus point
        for id_focus, focus_position in enumerate(focus_positions):
            if id_focus !=0:
                # if autostig for this grid, then must be done in the first
                # focus point
                self.autofocus_stig_current_slice = (
                    self.autofocus_stig_current_slice[0], False)
            operation_str = (
                    self.autofocus_stig_current_slice[0] * "Autostig "
                    + self.autofocus_stig_current_slice[1] * "Autofocus"
            )
            self.log(
                "Array-CTRL",
                f"Performing {operation_str} in autofocus point #{id_focus} in {grid_label}")
            AFAS_results.append([
                focus_position,
                self.do_autofocus_position(focus_position, grid_index, id_focus)
            ])
            if self.error_state != Error.none or self.pause_state == 1:
                # Immediately pause and save interruption info
                self.pause_acquisition(1)
                self.set_interruption_point(grid_index, 0)
                break
        AFAS_results = [
            result
            for result in AFAS_results
            if result[1]
        ]
        if AFAS_results:
            grid.AFAS_results = AFAS_results

    def do_heuristic_autofocus(self, tile_key):
        self.log('CTRL',
                       f'Processing tile {tile_key} for '
                       f'heuristic autofocus ')
        self.autofocus.process_image_for_heuristic_af(tile_key)
        wd_corr, sx_corr, sy_corr, within_range = (
            self.autofocus.get_heuristic_corrections(tile_key))
        if wd_corr is not None:
            self.log('CTRL',
                     'New corrections: '
                     f'{wd_corr:.6f}, '
                     f'{sx_corr:.6f}, '
                     f'{sy_corr:.6f}')
            if not within_range:
                # The difference in WD/STIG was too large.
                self.error_state = Error.wd_stig_difference
                self.pause_acquisition(1)
        else:
            self.log(
                'CTRL',
                'No estimates computed (need one additional slice) ')


    def do_autofocus_adjustments(self, grid_index):
        # Apply average WD/STIG from reference tiles
        # if tracking mode "Average" is selected.
        grid = self.gm[grid_index]
        if self.gm.array_mode:
            self.array_do_autofocus_adjustments(grid_index)
        if self.use_autofocus and self.autofocus.tracking_mode == 2:
            if self.autofocus.method == 0:
                self.log(
                    'CTRL',
                    'Applying average WD/STIG parameters '
                    '(SEM autofocus).')
            elif self.autofocus.method == 1:
                self.log(
                    'CTRL',
                    'Applying average WD/STIG parameters '
                    '(heuristic autofocus).')
            # Compute new grid average for WD and STIG
            avg_grid_wd = (
                grid.average_wd_of_autofocus_ref_tiles())

            avg_grid_stig_x, avg_grid_stig_y = (
                grid.average_stig_xy_of_autofocus_ref_tiles())

            if None not in [avg_grid_wd, avg_grid_stig_x , avg_grid_stig_y]:
                # Apply corrections. At the moment, all reference tiles are
                # checked individually if the difference in wd/stig from
                # the autofocus correction is within the permissable limit,
                # so there is no need to check the averages.
                # TODO: Make this more robust, for example allow individual
                # deviations above the limit if the average is within the limit,
                # or use fallbacks to previous values, neighbouring tiles...
                self.wd_default = avg_grid_wd
                self.stig_x_default = avg_grid_stig_x
                self.stig_y_default = avg_grid_stig_y
                # Update grid
                grid.set_wd_for_all_tiles(avg_grid_wd)
                grid.set_stig_xy_for_all_tiles(
                    [avg_grid_stig_x, avg_grid_stig_y])

        # If "Individual + Approximate" mode selected - approximate the working
        # distances and stig parameters for all non-autofocus tiles that are
        # active:
        if (self.use_autofocus
                and self.autofocus.tracking_mode == 0):
            self.autofocus.approximate_wd_stig_in_grid(grid_index)

        # If focus gradient active, adjust focus for grid(s):
        # TODO


    def array_do_autofocus_adjustments(self, grid_index):
        """Apply focus gradient on grid based on AFAS performed on the focus points"""
        grid = self.gm[grid_index]
        grid_label = grid.get_label(grid_index)
        if not hasattr(grid, "AFAS_results"):
            self.log(
                "Array-CTRL",
                f"No grid autofocus adjustment for {grid_label}"
            )
            return
        self.log("Array-CTRL", "Applying WD/STIG to the grid")
        grid.set_wd_stig_from_calibrated_points()

    def solve_deselected_ref_tiles(self):
        # Collect tile-ids to delete from active AFSS series if user deselected them
        keys_to_delete = []
        for tile_id, entries in self.autofocus.afss_wd_stig_corr.items():
            if self.slice_counter not in entries:
                keys_to_delete.append(tile_id)
        for tile_id in keys_to_delete:
            del self.autofocus.afss_wd_stig_corr[tile_id]
        return

    def afss_error_state(self) -> None:
        """Reset autofocus corrections, set the AFSS as inactive, and handle the error state."""
        self.autofocus.reset_afss_corrections()
        self.autofocus.afss_active = False
        self.error_state = Error.autofocus_afss
        self.pause_acquisition(1)

    def afss_validate_ref_tiles(self):
        """Ensures AFSS reference tiles are defined on exactly one grid.

        Validates that reference tiles exist on a single grid for use with the
        'Track selected, fit others (global)' autofocus tracking mode. Multiple
        grids with reference tiles can cause loss of valid working distances and
        Stigmator settings.

        Returns:
            A tuple containing:
            - grid_index (int): The index of the grid with reference tiles.
            - ref_tiles_ids (List[int]): The list of reference tile IDs for the identified grid.

        Raises:
            None: If validation fails (e.g., no reference tiles or multiple grids with ref. tiles),
            returns `None` and logs an error.
        """
        # Identify grids with AFSS reference tiles
        ref_tile_keys = {}
        for grid_index in range(self.gm.number_grids):
            ref_tiles = self.gm[grid_index].autofocus_ref_tiles()
            if ref_tiles:
                ref_tile_keys[grid_index] = ref_tiles

        if not ref_tile_keys:
            self.log('CTRL', "No grid contains AFSS reference tiles!")
            self.afss_error_state()
            return None  # Indicates no reference tiles found

        if len(ref_tile_keys) != 1:
            self.log('CTRL', "AFSS requires reference tiles from one grid only!")
            self.afss_error_state()
            return None  # Indicates validation failure

        grid_index, ref_tiles_ids = next(iter(ref_tile_keys.items()))
        return grid_index, ref_tiles_ids

    def afss_handle_series(self):
        """Handle Automated Focus/Stigmator Series (AFSS) for method 4."""
        if not (self.use_autofocus and self.autofocus.method == 4):
            return

        self.afss_compute_drifts = False
        self.do_afss_corrections = False
        af = self.autofocus

        # Call the new function to identify and validate reference tiles
        valid_grid = self.afss_validate_ref_tiles()
        if valid_grid is None:
            return  # Exit if validation fails

        # Extract grid index and reference tile IDs
        grid_index, ref_tiles_ids = valid_grid
        af.afss_grid_ind = grid_index

        # Postpone AFSS activation if offset is zero and some ref. tiles are already imaged
        if af.afss_offset == 0 and any(tile in self.tiles_acquired for tile in ref_tiles_ids):
            af.afss_next_activation += 1
            self.log('CTRL', "AFSS activation postponed (some ref. tiles already imaged)")

        # Determine if AFSS series is active
        series_active = (
                af.afss_next_activation <= self.slice_counter <= af.afss_next_activation + af.afss_rounds
                and not self.acq_paused
        )
        af.afss_active = self.use_autofocus and af.method == 4 and series_active

        # Handle AFSS perturbations if series is active
        af.afss_current_round = self.slice_counter - af.afss_next_activation
        if af.afss_active:
            self.afss_initialize_series(ref_tiles_ids)
            self.afss_apply_perturbations(grid_index)

    def afss_initialize_series(self, afss_ref_tile_ids):
        # Stores nominal AFSS settings at series start and computes WD/STIG multiplication factors
        af = self.autofocus
        if af.afss_current_round == 0:
            af.afss_data.update({
                'dwd': af.afss_wd_delta,
                'dsx': af.afss_stig_x_delta,
                'dsy': af.afss_stig_y_delta,
                'afss_rounds': af.afss_rounds,
                'ref_tiles': afss_ref_tile_ids,
            })
            af.get_afss_factors()

        # Initialize storage for original settings at the beginning of series
        if self.slice_counter == af.afss_next_activation:
            af.afss_wd_stig_orig = {}
        return

    def afss_apply_perturbations(self, grid_index):
        """Apply AFSS perturbations and manage series state."""

        # Alias
        af = self.autofocus

        # Apply perturbations for each reference tile
        delta_wd, delta_stig = 0, np.asarray([0, 0])
        for tile_index in af.afss_data['ref_tiles']:
            tile_key = f'{grid_index}.{tile_index}'
            tile = self.gm[grid_index][tile_index]

            # Store original WD and Stigmator settings
            if self.slice_counter == af.afss_next_activation:
                af.afss_wd_stig_orig[tile_key] = [[tile.wd, 0], np.array(tile.stig_xy)]

            # Apply perturbation based on mode
            factor = af.afss_perturbation_series[tile_index][af.afss_current_round]
            if af.afss_mode == FOCUS:
                delta_wd = factor * af.afss_data['dwd']
                tile.wd += delta_wd
            elif af.afss_mode == STIG_X:
                delta_stig = np.asarray((factor * af.afss_data['dsx'], 0))
                tile.stig_xy = np.asarray(tile.stig_xy) + delta_stig
            elif af.afss_mode == STIG_Y:
                delta_stig = np.asarray((0, factor * af.afss_data['dsy']))
                tile.stig_xy = np.asarray(tile.stig_xy) + delta_stig

        # Log perturbation details
        self.log('CTRL', af.format_afss_message(delta_wd, delta_stig))

        # Enable drift computation for non-reference slices in series
        if 0 < af.afss_current_round < af.afss_data['afss_rounds']:
            self.afss_compute_drifts = True

        # Enable corrections at series end
        self.do_afss_corrections = (af.afss_current_round == af.afss_data['afss_rounds'] - 1)

        return

    def compute_and_apply_afss_results(self, af, af_labels):
        """Handles processing of good AFSS fits."""
        self.log('CTRL', f'Processing {af_labels[af.afss_mode]} series.')
        if af.afss_drift_corrected:
            af.process_afss_collections()

        # Compute corrections
        af.fit_afss_collections(plot_results=True)
        self.verify_and_log_afss_results(af, af_labels)

    def verify_and_log_afss_results(self, af, af_labels):
        """Verifies AFSS results and logs them accordingly."""
        nr_good_fits, rej_fits, diffs_passed, rej_thr = af.afss_verify_results()

        if rej_fits:
            self.log_failed_afss_fits(rej_fits)

        if diffs_passed and nr_good_fits > 0:
            self.apply_and_log_afss_corr(af)
        else:
            # AFSS results did not pass thresholding or no good fit was found:
            rej_tiles = copy.deepcopy(rej_thr)
            self.handle_afss_rejected_fits(af, af_labels, diffs_passed, nr_good_fits, rej_thr, rej_tiles)

    def log_failed_afss_fits(self, rej_fits):
        """Logs AFSS ref. tiles that failed to meet threshold."""
        self.log('CTRL', f'Reliable results could not be found for following tiles:')
        for val in rej_fits.values():
            self.log('CTRL', val[1])

    def apply_and_log_afss_corr(self, af):
        """Applies AFSS corrections and log results based on consensus mode."""
        log_msgs = af.apply_afss_corrections()

        if af.afss_filter_outliers and af.afss_stats['n_outliers'] != 0:
            self.log('CTRL', f'Discarding {af.afss_stats["n_outliers"]} outlier(s) from averaging.')

        self.log_afss_verified_stats(af)

        if af.afss_consensus_mode == 1 or (af.afss_consensus_mode == 2 and af.afss_mode == FOCUS):
            self.log_afss_specific_corrections(log_msgs)
        else:
            self.log_afss_avg_corrections(af)

        # Finalize successful series
        self.close_passed_afss_series(af)
        return

    def log_afss_verified_stats(self, af):
        # Log info about results of either Focus or Stigmator series
        n_fail = af.afss_stats['n_failed']
        n_lim = af.afss_stats['n_out_of_lim']
        n_outs = af.afss_stats['n_outliers']
        msg = f'Failed/over RMSE limit/filtered fits: {n_fail}/{n_lim}/{n_outs}'
        self.log('CTRL', msg)

    def close_passed_afss_series(self, af):
        # Reset fail counter of current afss mode if AFSS run was successful
        self.afss_fail_counter[af.afss_mode] = -1
        af.afss_mode = af.next_afss_mode()
        af.afss_upcoming_mode = af.next_afss_mode()

    def log_afss_specific_corrections(self, log_msgs):
        """Applies corrections in consensus mode."""
        self.log('CTRL', 'Applying corrections to all tracked tiles:')
        for msg in log_msgs.values():
            self.add_to_main_log(msg)
            utils.log_info(msg.split(':')[0], msg.split(':')[1][1:])

    def log_afss_avg_corrections(self, af):
        """Applies average corrections."""
        mean_diff = af.afss_stats['avg']
        dx = {FOCUS: ['WD', f'{mean_diff * 10 ** 6:.3f} um'],
              STIG_X: ['StigX', f'{mean_diff:.3f} %'],
              STIG_Y: ['StigY', f'{mean_diff:.3f} %']}
        msg = f'Applying average {dx[af.afss_mode][0]} correction {dx[af.afss_mode][1]} to all tracked tiles.'
        self.log('CTRL', msg)

    def handle_afss_rejected_fits(self, af, af_labels, diffs_passed, nr_good_fits, rej_thr, rejected_tiles):
        """Handles rejected fits, logging, and resetting values."""
        self.log_afss_verified_stats(af)
        if nr_good_fits == -1:
            self.log('CTRL', f'{af_labels[af.afss_mode]} average correction could not be estimated.')
            self.log('CTRL', f'Resetting original {af_labels[af.afss_mode]} values.')
            af.afss_set_orig_wd_stig()
        elif nr_good_fits == 0:
            self.log('CTRL', 'Interpolation of all tracked tiles failed.')
            self.log('CTRL', f'Resetting original {af_labels[af.afss_mode]} values.')
            af.afss_set_orig_wd_stig()
        elif not diffs_passed:
            # Handles situations when WD/STIG corrections are out of permitted ranges
            if af.afss_consensus_mode == 0 or (af.afss_consensus_mode == 2 and af.afss_mode != FOCUS):
                self.afss_avg_out_of_range(af, af_labels, rej_thr)
            else:
                self.afss_spec_diffs_out_of_range(af, af_labels, rej_thr, rejected_tiles)

        self.close_not_passed_afss_series(af)
        return

    def afss_avg_out_of_range(self, af, af_labels, rej_thr):
        msg_0 = list(rej_thr.values())[0][1]
        msg_1 = f'{af_labels[af.afss_mode]} average correction is out of the permitted range!'
        msg_2 = f'Resetting original {af_labels[af.afss_mode]} values.'
        for msg in [msg_0, msg_1, msg_2]:
            self.log('CTRL', msg)

        af.afss_set_orig_wd_stig()
        return

    def afss_spec_diffs_out_of_range(self, af, af_labels, rej_thr, rejected_tiles):

        # Apply corrections and log them
        log_msgs = af.apply_afss_corrections()
        for msg in log_msgs.values():
            self.add_to_main_log(msg)
            utils.log_info(msg.split(':')[0], msg.split(':')[1][1:])

        msg = f'{af_labels[af.afss_mode]} corrections of following tiles discarded (out of permitted range):'
        self.log('CTRL', msg)

        # Reset corrections that are out of permitted range and ensure that orig values are reset
        for tile_key, val in rej_thr.items():
            self.log('CTRL', val[1])
            grid_index, tile_index = map(int, str.split(tile_key, '.'))
            orig_wd = rejected_tiles[tile_key][2][0][0]
            orig_stig_xy = rejected_tiles[tile_key][2][1]
            self.gm[grid_index][tile_index].wd = orig_wd
            af.afss_wd_stig_orig[tile_key][0][0] = orig_wd
            self.gm[grid_index][tile_index].stig_xy = orig_stig_xy
            af.afss_wd_stig_orig[tile_key][1] = orig_stig_xy

    def close_not_passed_afss_series(self, af):
        # Log unsuccessful AFSS run
        self.afss_fail_counter[af.afss_mode] += 1
        # Comment-out next line if same AFSS mode should be repeated when run unsuccessful
        af.afss_mode = af.next_afss_mode()

        # Safety feature in case of AFSS failed too many times (disabled if user selected -1)
        afss_safe_mode = af.afss_max_fails != -1  # Safety feature
        if any(v == af.afss_max_fails for v in self.afss_fail_counter.values()) \
                and afss_safe_mode:
            self.log('CTRL', 'Automated Focus/Stig series failed too many times.')
            self.afss_error_state()

    def process_afss_autofocus(self):
        """Main function to process AFSS."""

        # Pre-process and compute shifts between image pairs
        af = self.autofocus
        self.solve_deselected_ref_tiles()
        if self.afss_compute_drifts:
            af.afss_compute_pair_shifts()

        # Skip if AFSS run incomplete
        if not self.do_afss_corrections:
            return

        # Process results if good fits
        self.compute_and_apply_afss_results(af, AFSS_LABELS)

        # Finalize processing
        af.reset_afss_corrections()
        af.afss_active = False
        acq_active = self.acq_paused or self.stack_completed
        afss_err = self.error_state is not Error.autofocus_afss
        af.afss_next_activation += af.interval
        if self.slice_counter + 1 != self.number_slices and acq_active and not afss_err:
            self.log('CTRL', f'{AFSS_LABELS[af.afss_mode]} run will be triggered at slice {af.afss_next_activation}')

        # Reset original WD/STIG values if background mode is checked
        if af.afss_background_mode:
            af.afss_set_orig_wd_stig()
            self.log('CTRL', 'Background mode active. Resetting original WD/Stig values.')
        return

    def lock_wd_stig(self):
        self.locked_wd = self.sem.get_wd()
        self.locked_stig_x = self.sem.get_stig_x()
        self.locked_stig_y = self.sem.get_stig_y()
        self.wd_stig_locked = True

    def lock_mag(self):
        self.locked_mag = self.sem.get_mag()
        self.mag_locked = True
        self.log(
            'SEM',
            f'Locked magnification: {self.locked_mag}')

    def set_default_wd_stig(self):
        """Set wd/stig to target default values."""
        self.sem.set_wd(self.wd_default)
        self.sem.set_stig_xy(self.stig_x_default, self.stig_y_default)
        self.log(
            'SEM',
            'Adjusted ' + utils.format_wd_stig(
            self.wd_default, self.stig_x_default, self.stig_y_default))

    def check_locked_wd_stig(self):
        """Check if wd/stig was accidentally changed and restore targets."""
        change_detected = False
        diff_wd = abs(self.sem.get_wd() - self.locked_wd)
        diff_stig_x = abs(self.sem.get_stig_x() - self.locked_stig_x)
        diff_stig_y = abs(self.sem.get_stig_y() - self.locked_stig_y)

        if diff_wd > 0.000001:
            change_detected = True
            self.log(
                'SEM',
                'Warning: Change in working distance detected.',
                'warning')
            # Restore previous working distance
            self.sem.set_wd(self.locked_wd)
            self.log(
                'SEM',
                'Restored previous working distance.')

        if (diff_stig_x > 0.000001 or diff_stig_y > 0.000001):
            change_detected = True
            self.log(
                'SEM',
                'Warning: Change in stigmation settings detected.',
                'warning')
            # Restore previous settings
            self.sem.set_stig_xy(self.locked_stig_x, self.locked_stig_y)
            self.log(
                'SEM',
                'Restored previous stigmation settings.')
        if change_detected:
            self.main_controls_trigger.transmit('FOCUS ALERT')

    def check_locked_mag(self):
        """Check if mag was accidentally changed and restore target mag."""
        current_mag = self.sem.get_mag()
        if current_mag != self.locked_mag:
            self.log(
                'SEM',
                'Warning: Change in magnification detected.',
                'warning')
            self.log(
                'SEM',
                f'Current mag: {current_mag};'
                f' target mag: {self.locked_mag}')
            # Restore previous magnification
            self.sem.set_mag(self.locked_mag)
            self.log(
                'SEM',
                'Restored previous magnification.')
            self.main_controls_trigger.transmit('MAG ALERT')

    def reset_acquisition(self):
        self.slice_counter = 0
        self.total_z_diff = 0
        self.stack_completed = False
        self.acq_paused = False
        self.acq_interrupted = False
        self.acq_interrupted_at = []
        self.tiles_acquired = []
        self.grids_acquired = []

    def add_to_main_log(self, msg):
        # TODO (BT): Remove this method and add log handler for the session logs
        """Add entry to the Main Controls log."""
        msg = utils.format_log_entry(msg)
        # Store entry in main log file
        if self.main_log_file is not None:
            self.main_log_file.write(msg + '\n')
        # Send entry to Main Controls via queue and trigger
        # self.main_controls_trigger.transmit(msg)

    def add_to_incident_log(self, msg):
        """Add msg to the incident log file (after formatting it) and show it
        in the incident log in the Viewport (monitoring tab).
        """
        timestamp = str(datetime.datetime.now())[:-7]
        msg = f'{timestamp} | Slice {self.slice_counter}: {msg}'
        if self.incident_log_file is not None:
            self.incident_log_file.write(msg + '\n')
        # Signal to main window to update incident log in Viewport
        self.main_controls_trigger.transmit('INCIDENT LOG', msg)

    def pause_acquisition(self, pause_state):
        """Pause the current acquisition."""
        # Pause immediately after the current image is acquired
        if pause_state == 1:
            self.pause_state = 1
            self.acq_paused = True
        # Pause after finishing current slice and cutting
        elif pause_state == 2:
            self.pause_state = 2
            self.acq_paused = True

    def set_interruption_point(self, grid_index, tile_index, during_acq=True):
        """Save grid/tile position where interruption occurred
        during an acquisition.
        """
        self.acq_interrupted = True
        self.acq_interrupted_at = [grid_index, tile_index]
        if not during_acq:
            # Mark grids/tiles before interruption point as acquired
            self.grids_acquired = []
            for g in range(self.gm.number_grids):
                if g == grid_index:
                    break
                self.grids_acquired.append(g)
            self.tiles_acquired = []
            for t in self.gm[grid_index].active_tiles:
                if t == tile_index:
                    break
                self.tiles_acquired.append(t)

    def reset_error_state(self):
        self.error_state = Error.none
        self.error_info = ''
