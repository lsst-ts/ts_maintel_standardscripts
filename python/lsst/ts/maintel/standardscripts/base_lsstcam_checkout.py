# This file is part of ts_maintel_standardscripts.
#
# Developed for the Vera C. Rubin Observatory Telescope and Site Systems.
# This product includes software developed by the LSST Project
# (https://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

__all__ = ["BaseLsstCamCheckout"]

import asyncio
from contextlib import asynccontextmanager

import yaml
from lsst.ts import salobj, utils
from lsst.ts.observatory.control.maintel.lsstcam import LSSTCam, LSSTCamUsages


class BaseLsstCamCheckout(salobj.BaseScript):
    """Common implementation for LSSTCam OODS ingestion checkouts.

    Concrete subclasses select the number and duration of DARK exposures.
    This base class verifies that LSSTCam is enabled, logs the current
    instrument configuration, takes the requested DARK frames, and checks
    that they were successfully ingested by MTOODS and WFOODS.

    Parameters
    ----------
    index : `int`
        Index of Script SAL component.
    descr : `str`
        Description of the concrete SAL script.

    Notes
    -----
    **Checkpoints**

    - "Checking Component Status": Before verifying CSCs are enabled.
    - "Checking LSSTCam Setup": Logs installed and available filters.
    - "Taking and verifying ingestion for dark frame N of M.": Before taking
      and verifying each dark frame.

    Each exposure requires 189 science-sensor ingestions from MTOODS and eight
    wavefront-sensor ingestions from WFOODS within ``self.ingestion_timeout``
    seconds after the camera publishes ``endReadout``. After science ingestion
    completes, the script waits up to ``self.guider_ingestion_grace_period``
    seconds for eight guider-sensor ingestions. Guider ingestion is reported
    but is not required by the checkout.

    For each OODS service the script logs the ingestion time, from
    ``endReadout`` to the last required ingestion, and warns when it exceeds
    ``self.ingestion_warning_threshold`` seconds. Slow ingestion delays the
    MTAOS corrections even when the checkout passes.

    DARK frames exercise image acquisition and OODS ingestion, including WFS
    coverage, without opening the shutter.
    """

    _EXPECTED_SCIENCE_SENSOR_PAIRS = frozenset(
        (raft, sensor)
        for raft in (
            "R01",
            "R02",
            "R03",
            "R10",
            "R11",
            "R12",
            "R13",
            "R14",
            "R20",
            "R21",
            "R22",
            "R23",
            "R24",
            "R30",
            "R31",
            "R32",
            "R33",
            "R34",
            "R41",
            "R42",
            "R43",
        )
        for sensor in (
            "S00",
            "S01",
            "S02",
            "S10",
            "S11",
            "S12",
            "S20",
            "S21",
            "S22",
        )
    )
    _EXPECTED_WFS_SENSOR_PAIRS = frozenset(
        (raft, sensor)
        for raft in ("R00", "R04", "R40", "R44")
        for sensor in ("SW0", "SW1")
    )
    _EXPECTED_GUIDER_SENSOR_PAIRS = frozenset(
        (raft, sensor)
        for raft in ("R00", "R04", "R40", "R44")
        for sensor in ("SG0", "SG1")
    )

    def __init__(self, index: int, descr: str) -> None:
        super().__init__(index=index, descr=descr)
        self.lsstcam = None
        self.wfoods = None
        self.dark_exptime: float | None = None
        self.ndarks: int | None = None
        # Normal ingestion completes in about 7s (99% within ~10s).
        self.ingestion_timeout = 15
        self.ingestion_warning_threshold = 10
        self.expected_dark_ingest_science = len(self._EXPECTED_SCIENCE_SENSOR_PAIRS)
        self.expected_dark_ingest_wfs = len(self._EXPECTED_WFS_SENSOR_PAIRS)
        self.expected_dark_ingest_guider = len(self._EXPECTED_GUIDER_SENSOR_PAIRS)
        self.guider_ingestion_grace_period = 5
        self.program = None
        self.reason = None
        self.note = None
        self.current_filter = None
        self.available_filters = None

    @classmethod
    def get_schema(cls):
        """Return the JSON schema for configuring this script."""
        schema_yaml = """
            $schema: http://json-schema.org/draft-07/schema#
            $id: https://github.com/lsst-ts/ts_maintel_standardscripts/base_lsstcam_checkout.yaml
            title: BaseLsstCamCheckout v1
            description: Common configuration for LSSTCam OODS ingestion checkouts.
            type: object
            properties:
              program:
                description: Optional name of the program this data belongs to.
                anyOf:
                  - type: string
                  - type: "null"
                default: "BLOCK-T594"
              reason:
                description: Optional reason for taking the data.
                anyOf:
                  - type: string
                  - type: "null"
                default: "LSSTCamCheckout"
              note:
                description: A descriptive note about the image being taken.
                anyOf:
                  - type: string
                  - type: "null"
              ignore:
                description: >-
                  CSCs from the LSSTCam group to ignore in status check.
                  Name must match those in self.lsstcam.components, e.g.
                  mtheaderservice, etc.
                type: array
                items:
                  type: string
            additionalProperties: false
        """
        return yaml.safe_load(schema_yaml)

    async def configure_camera(self) -> None:
        """Initialize LSSTCam if it is not already initialized."""
        if self.lsstcam is None:
            self.log.debug("Creating LSSTCam instance.")
            self.lsstcam = LSSTCam(
                domain=self.domain,
                intended_usage=LSSTCamUsages.All,
                log=self.log,
                tcs_ready_to_take_data=None,
            )
            await self.lsstcam.start_task
        else:
            self.log.debug("LSSTCam already initialized.")

    async def configure_wfoods(self) -> None:
        """Initialize the WFOODS remote if it is not already initialized."""
        if self.wfoods is None:
            self.log.debug("Creating WFOODS remote.")
            self.wfoods = salobj.Remote(
                self.domain,
                "WFOODS",
                readonly=True,
                include=["imageInOODS"],
            )
            await self.wfoods.start_task
        else:
            self.log.debug("WFOODS remote already initialized.")

    async def configure(self, config):
        """Configure the script, LSSTCam object, and WFOODS remote.

        Parameters
        ----------
        config : types.SimpleNamespace
            Script configuration object, as defined by the schema.

        """
        self.program = getattr(config, "program", None)
        self.reason = getattr(config, "reason", None)
        self.note = getattr(config, "note", None)

        await self.configure_camera()
        await self.configure_wfoods()

        if hasattr(config, "ignore"):
            self.lsstcam.disable_checks_for_components(components=config.ignore)

    def set_metadata(self, metadata):
        """Set estimated duration and metadata."""
        dark_duration = (
            self.dark_exptime
            + self.ingestion_timeout
            + self.guider_ingestion_grace_period
            + self.lsstcam.read_out_time
        )

        metadata.duration = self.ndarks * dark_duration
        metadata.instrument = "LSSTCam"
        if self.program is not None:
            metadata.survey = self.program

    async def run(self):
        await self.assert_feasibility()
        await self.log_setup_info()

        await self.verify_dark_frames()

    async def assert_feasibility(self):
        """Check that all required components are enabled and ready."""
        await self.checkpoint("Checking components status.")

        await self.lsstcam.assert_all_enabled()

    async def log_setup_info(self):
        """Log current LSSTCam configuration.

        Logs the current filter in the beam and the available filter names.
        Failures are logged as warnings and do not abort the check.

        Notes
        -----
        ``self.current_filter`` may be set to `None` if the current filter
        cannot be retrieved.
        """
        await self.checkpoint("Checking LSSTCam Setup.")

        try:
            self.current_filter = await self.lsstcam.get_current_filter()
            self.log.info(f"Current filter in beam: {self.current_filter}.")
        except Exception:
            self.log.warning("Could not retrieve current filter.", exc_info=True)
            self.current_filter = None

        try:
            self.available_filters = await self.lsstcam.get_available_filters()
            self.log.info(f"Available filters: {self.available_filters}.")
        except Exception:
            self.log.warning("Could not retrieve available filters.", exc_info=True)

    async def verify_dark_frames(self):
        """Take dark frames and verify MTOODS and WFOODS ingestion.

        Each image is taken inside ``ingested_image()``, which flushes the
        MTOODS and WFOODS queues, waits up to ``self.ingestion_timeout``, and
        validates ingestion for the latest exposure.

        Raises
        ------
        RuntimeError
            If ingestion validation fails.
        """
        for index in range(1, self.ndarks + 1):
            await self.checkpoint(
                f"Taking and verifying ingestion for dark frame "
                f"{index} of {self.ndarks}."
            )
            self.log.info(f"Taking dark frame {index} of {self.ndarks}.")
            async with self.ingested_image(
                expected_science=self.expected_dark_ingest_science,
                expected_wfs=self.expected_dark_ingest_wfs,
                image_label="dark",
            ):
                exposure_ids = await self.lsstcam.take_darks(
                    exptime=self.dark_exptime,
                    ndarks=1,
                    program=self.program,
                    reason=self.reason,
                    note=self.note,
                )
                self.log.info(
                    f"Dark exposure id {index} of {self.ndarks}: {exposure_ids[0]}."
                )

    @asynccontextmanager
    async def ingested_image(
        self,
        expected_science,
        expected_wfs,
        image_label,
    ):
        """Flush OODS events, run image acquisition, then validate.

        Logs the total expected ingestion count, flushes MTOODS and WFOODS
        events, runs the camera command inside the context, and verifies
        ingestion for the latest exposure. Only events related to the current
        exposure are considered. After the command completes, it waits up to
        ``self.ingestion_timeout`` seconds for ingestion events and validates
        that the expected number of science and WFS ingestions are received.
        Once science ingestion is complete, guider ingestion is observed for
        up to ``self.guider_ingestion_grace_period`` additional seconds.
        Missing guider ingestions are reported but do not fail validation.

        Ingestion times are measured from the ``endReadout`` event of the
        exposure.

        Parameters
        ----------
        expected_science : `int`
            Expected number of MTOODS science-sensor ingestions.
        expected_wfs : `int`
            Expected number of WFOODS wavefront-sensor ingestions.
        image_label : `str`
            Label for the image type, used in log and error messages.

        Raises
        ------
        RuntimeError
            If no post-flush events arrive in time or the expected
            number of science or WFS ingestions is not reached within
            the timeout.
        """

        expected_total = expected_science + expected_wfs
        self.log.info(
            f"Expecting {expected_total} required ingestions "
            f"({expected_science} science sensors, "
            f"{expected_wfs} WFS sensors) "
            f"for '{image_label}' image."
        )

        flush_time = utils.current_tai()
        self.lsstcam.rem.mtoods.evt_imageInOODS.flush()
        self.wfoods.evt_imageInOODS.flush()
        self.lsstcam.rem.mtcamera.evt_endReadout.flush()

        try:
            yield
        except Exception:
            raise
        else:
            end_readout_time = (
                await self.lsstcam.rem.mtcamera.evt_endReadout.next(
                    flush=False, timeout=self.lsstcam.fast_timeout
                )
            ).private_sndStamp

            self.log.info(
                f"Waiting for MTOODS '{image_label}' science ingestion events "
                f"for the latest exposure."
            )
            self.log.info(
                f"Waiting for WFOODS '{image_label}' WFS ingestion events "
                f"for the latest exposure."
            )

            (
                (mtoods_events, mtoods_obsid),
                (wfoods_events, wfoods_obsid),
            ) = await asyncio.gather(
                self._collect_ingestion_events(
                    topic=self.lsstcam.rem.mtoods.evt_imageInOODS,
                    oods_name="MTOODS",
                    flush_time=flush_time,
                ),
                self._collect_ingestion_events(
                    topic=self.wfoods.evt_imageInOODS,
                    oods_name="WFOODS",
                    flush_time=flush_time,
                ),
            )
            self._validate_ingestion(
                mtoods_events=mtoods_events,
                mtoods_obsid=mtoods_obsid,
                wfoods_events=wfoods_events,
                wfoods_obsid=wfoods_obsid,
                expected_science=expected_science,
                expected_wfs=expected_wfs,
                image_label=image_label,
                end_readout_time=end_readout_time,
            )

    async def _collect_ingestion_events(
        self,
        topic,
        oods_name,
        flush_time,
    ):
        """Collect one OODS service's events emitted after flush time.

        Parameters
        ----------
        topic : `salobj.topics.RemoteEvent`
            OODS ``imageInOODS`` event topic.
        oods_name : `str`
            Name of the OODS service, used in log messages.
        flush_time : `float`
            TAI timestamp; events before this are ignored.

        Notes
        -----
        MTOODS collection requires science sensors and then continues for a
        configured interval to observe guider ingestion. WFOODS collection
        requires WFS sensors and has no additional ingestion phase.

        Returns
        -------
        ingestion_events : `list`
            All valid ingestion events for the tracked obsid.
        observed_obsid : `str` or `None`
            The obsid being tracked, or `None` if no events
            arrived.
        """
        if oods_name == "MTOODS":
            required_sensor_pairs = self._EXPECTED_SCIENCE_SENSOR_PAIRS
            required_expected_count = self.expected_dark_ingest_science
            guider_sensor_pairs = self._EXPECTED_GUIDER_SENSOR_PAIRS
            guider_expected_count = self.expected_dark_ingest_guider
        elif oods_name == "WFOODS":
            required_sensor_pairs = self._EXPECTED_WFS_SENSOR_PAIRS
            required_expected_count = self.expected_dark_ingest_wfs
            guider_sensor_pairs = frozenset()
            guider_expected_count = 0
        else:
            raise ValueError(f"Unsupported OODS service: {oods_name}.")

        ingestion_events = []
        required_pairs = set()
        guider_pairs = set()
        observed_obsid = None

        if required_expected_count == 0:
            return ingestion_events, observed_obsid

        async def collect_events(target_pairs, target_count, event_timeout):
            nonlocal observed_obsid
            while len(target_pairs) < target_count:
                # Wait for the next ingestion event
                try:
                    ingest_event = await topic.next(flush=False, timeout=event_timeout)
                except asyncio.TimeoutError:
                    return

                # Ignore events that were emitted before the flush
                if ingest_event.private_sndStamp < flush_time:
                    self.log.warning(
                        f"Ignoring pre-flush ingestion event with obsid "
                        f"{getattr(ingest_event, 'obsid', '<unknown>')}."
                    )
                    continue

                # Track events for the first observed obsid and ignore others
                if observed_obsid is None:
                    observed_obsid = ingest_event.obsid
                    self.log.debug(f"Tracking ingestion for obsid {observed_obsid}.")
                elif ingest_event.obsid != observed_obsid:
                    self.log.warning(
                        f"Ignoring ingestion event for unexpected obsid "
                        f"{ingest_event.obsid} (expected {observed_obsid})."
                    )
                    continue

                # Process the valid ingestion events
                ingestion_events.append(ingest_event)
                if ingest_event.statusCode == 0:
                    sensor_pair = (ingest_event.raft, ingest_event.sensor)
                    if sensor_pair in required_sensor_pairs:
                        required_pairs.add(sensor_pair)
                    if sensor_pair in guider_sensor_pairs:
                        guider_pairs.add(sensor_pair)
                self.log.debug(
                    f"Collected {oods_name} ingestion event for "
                    f"{ingest_event.obsid}, "
                    f"raft={ingest_event.raft}, sensor={ingest_event.sensor}."
                )

        # Wait for events to be collected until timeout
        try:
            await asyncio.wait_for(
                collect_events(
                    required_pairs,
                    required_expected_count,
                    self.ingestion_timeout,
                ),
                timeout=self.ingestion_timeout,
            )
        except asyncio.TimeoutError:
            pass

        if (
            guider_sensor_pairs
            and len(required_pairs) >= required_expected_count
            and len(guider_pairs) < guider_expected_count
        ):
            remaining = guider_expected_count - len(guider_pairs)
            self.log.info(
                f"Waiting up to {self.guider_ingestion_grace_period} seconds for "
                f"the remaining {remaining} of {guider_expected_count} guider "
                f"sensor ingestions for obsid {observed_obsid}."
            )
            try:
                await asyncio.wait_for(
                    collect_events(
                        guider_pairs,
                        guider_expected_count,
                        self.guider_ingestion_grace_period,
                    ),
                    timeout=self.guider_ingestion_grace_period,
                )
            except asyncio.TimeoutError:
                pass

        return ingestion_events, observed_obsid

    def _validate_ingestion(
        self,
        mtoods_events,
        mtoods_obsid,
        wfoods_events,
        wfoods_obsid,
        expected_science,
        expected_wfs,
        image_label,
        end_readout_time,
    ):
        """Validate collected ingestion events.

        Check that MTOODS received the expected science sensors and WFOODS
        received the expected wavefront sensors for the same exposure.
        Guider events observed in MTOODS are reported but do not contribute
        to the required total. On success, the time from ``endReadout`` to
        the last required ingestion of each OODS service is logged, with a
        warning when it exceeds ``self.ingestion_warning_threshold`` seconds.

        Parameters
        ----------
        mtoods_events : `list`
            MTOODS events for the observed exposure.
        mtoods_obsid : `str` or `None`
            The obsid tracked from MTOODS.
        wfoods_events : `list`
            WFOODS events for the observed exposure.
        wfoods_obsid : `str` or `None`
            The obsid tracked from WFOODS.
        expected_science : `int`
            Expected number of MTOODS science-sensor ingestions.
        expected_wfs : `int`
            Expected number of WFOODS wavefront-sensor ingestions.
        image_label : `str`
            Label for the image type, used in log and error
            messages.
        end_readout_time : `float`
            TAI timestamp of the exposure's ``endReadout`` event, which
            ingestion times are measured from.

        Raises
        ------
        RuntimeError
            If required events were not received, the OODS services report
            different obsids, or the expected counts are not met.
        """
        if expected_science > 0 and not mtoods_events:
            raise RuntimeError(
                f"No MTOODS '{image_label}' science ingestion events received "
                f"for the latest exposure within "
                f"{self.ingestion_timeout} seconds after readout. This usually "
                f"means there is a problem with MTOODS image ingestion."
            )

        if expected_wfs > 0 and not wfoods_events:
            raise RuntimeError(
                f"No WFOODS '{image_label}' WFS ingestion events received "
                f"for the latest exposure within "
                f"{self.ingestion_timeout} seconds after readout. This usually "
                f"means there is a problem with WFOODS image ingestion."
            )

        if (
            mtoods_obsid is not None
            and wfoods_obsid is not None
            and mtoods_obsid != wfoods_obsid
        ):
            raise RuntimeError(
                f"MTOODS and WFOODS reported different obsids for the "
                f"'{image_label}' exposure: {mtoods_obsid} and {wfoods_obsid}."
            )

        science_pairs, guider_pairs, _ = self._count_sensor_types(mtoods_events)
        _, _, wfs_pairs = self._count_sensor_types(wfoods_events)
        missing_science_pairs = self._EXPECTED_SCIENCE_SENSOR_PAIRS - science_pairs
        missing_guider_pairs = self._EXPECTED_GUIDER_SENSOR_PAIRS - guider_pairs
        missing_wfs_pairs = self._EXPECTED_WFS_SENSOR_PAIRS - wfs_pairs
        science_count = len(science_pairs)
        guider_count = len(guider_pairs)
        wfs_count = len(wfs_pairs)

        observed_obsid = mtoods_obsid or wfoods_obsid
        expected_total = expected_science + expected_wfs
        received_total = science_count + wfs_count

        is_incomplete = science_count < expected_science or wfs_count < expected_wfs

        if is_incomplete:
            if science_count < expected_science:
                self.log.warning(
                    f"Incomplete {image_label} science-sensor ingestion for obsid "
                    f"{observed_obsid}.\n"
                    f"Science sensors not successfully ingested: "
                    f"{self._group_by_raft(missing_science_pairs)}.\n"
                    f"Science sensors ingested: "
                    f"{self._group_by_raft(science_pairs)}."
                )
            if wfs_count < expected_wfs:
                self.log.warning(
                    f"Incomplete {image_label} WFS ingestion for obsid "
                    f"{observed_obsid}.\n"
                    f"WFS sensors not successfully ingested: "
                    f"{self._group_by_raft(missing_wfs_pairs)}.\n"
                    f"WFS sensors ingested: "
                    f"{self._group_by_raft(wfs_pairs)}."
                )

            raise RuntimeError(
                f"{image_label.capitalize()} ingestion "
                f"incomplete for obsid {observed_obsid}. "
                f"Received {received_total}/{expected_total} "
                f"required ingestions "
                f"({science_count}/{expected_science} science sensors, "
                f"{wfs_count}/{expected_wfs} WFS sensors) "
                f"within {self.ingestion_timeout} seconds after readout. "
                f"Required ingestion normally completes about 7 seconds "
                f"after readout, so this indicates slow or stalled OODS "
                f"ingestion."
            )

        if guider_count >= self.expected_dark_ingest_guider:
            self.log.info(
                f"Observed {guider_count}/{self.expected_dark_ingest_guider} "
                f"guider sensor ingestions for obsid {observed_obsid}."
            )
        elif guider_count == 0:
            self.log.warning(
                f"Incomplete {image_label} guider-sensor ingestion for obsid "
                f"{observed_obsid}.\n"
                f"Guider sensors not successfully ingested: "
                f"{self._group_by_raft(missing_guider_pairs)}.\n"
                f"Guider sensors ingested: {self._group_by_raft(guider_pairs)}.\n\n"
                f"No guider sensor ingestions were observed within "
                f"{self.guider_ingestion_grace_period} seconds after science "
                f"ingestion completed for obsid {observed_obsid}. LSSTCam "
                f"requested initialization of all "
                f"{self.expected_dark_ingest_guider} default guider ROIs, but "
                f"the camera may not be configured to produce guider data."
            )
        else:
            self.log.warning(
                f"Incomplete {image_label} guider-sensor ingestion for obsid "
                f"{observed_obsid}.\n"
                f"Guider sensors not successfully ingested: "
                f"{self._group_by_raft(missing_guider_pairs)}.\n"
                f"Guider sensors ingested: {self._group_by_raft(guider_pairs)}.\n\n"
                f"Observed {guider_count}/{self.expected_dark_ingest_guider} "
                f"guider sensor ingestions within "
                f"{self.guider_ingestion_grace_period} seconds after science "
                f"ingestion completed for obsid {observed_obsid}. "
                f"LSSTCam requested all {self.expected_dark_ingest_guider} "
                f"default guider ROIs. Check the camera guider configuration "
                f"and MTOODS ingestion."
            )

        # Seconds from endReadout to the last required ingestion in each OODS.
        ingestion_times = {}
        for label, events, pairs in (
            ("MTOODS science sensors", mtoods_events, science_pairs),
            ("WFOODS WFS sensors", wfoods_events, wfs_pairs),
        ):
            if pairs:
                last_ingestion_time = max(
                    event.private_sndStamp
                    for event in events
                    if event.statusCode == 0 and (event.raft, event.sensor) in pairs
                )
                ingestion_times[label] = last_ingestion_time - end_readout_time
        timing = ", ".join(
            f"{label} {elapsed:.1f} s" for label, elapsed in ingestion_times.items()
        )

        self.log.info(
            f"{image_label.capitalize()} exposure ingestion "
            f"verified successfully: {received_total} required sensors "
            f"({science_count} science sensors, {wfs_count} WFS sensors) "
            f"for obsid {observed_obsid}. "
            f"Ingestion time after endReadout: {timing}."
        )

        if any(
            elapsed > self.ingestion_warning_threshold
            for elapsed in ingestion_times.values()
        ):
            self.log.warning(
                f"Slow {image_label} ingestion for obsid {observed_obsid}: "
                f"required ingestion took more than "
                f"{self.ingestion_warning_threshold} seconds after endReadout "
                f"({timing}). Slow ingestion delays the MTAOS corrections."
            )

    @staticmethod
    def _group_by_raft(pairs):
        """Group sensor names by raft for readable log output.

        Parameters
        ----------
        pairs : `set`
            Set of ``(raft, sensor)`` tuples.

        Returns
        -------
        grouped : `dict`
            Sorted mapping of raft name to sorted list of
            sensor names, e.g.
            ``{R00: [S00, S01], R01: [S00]}``.
        """
        grouped = {}
        for raft, sensor in sorted(pairs):
            grouped.setdefault(raft, []).append(sensor)
        return grouped

    def _count_sensor_types(self, ingestion_events):
        """Count successful unique science, guider and WFS sensor pairs.

        Parameters
        ----------
        ingestion_events : `list`
            Ingestion events to classify by sensor type.

        Returns
        -------
        science_pairs : `set`
            Unique ``(raft, sensor)`` pairs for science sensors.
        guider_pairs : `set`
            Unique ``(raft, sensor)`` pairs for guider sensors.
        wfs_pairs : `set`
            Unique ``(raft, sensor)`` pairs for wavefront
            sensors.
        """
        science_pairs = set()
        guider_pairs = set()
        wfs_pairs = set()

        for event in ingestion_events:
            pair = (event.raft, event.sensor)
            if event.statusCode != 0:
                continue
            if pair in self._EXPECTED_SCIENCE_SENSOR_PAIRS:
                science_pairs.add(pair)
            elif pair in self._EXPECTED_GUIDER_SENSOR_PAIRS:
                guider_pairs.add(pair)
            elif pair in self._EXPECTED_WFS_SENSOR_PAIRS:
                wfs_pairs.add(pair)

        return science_pairs, guider_pairs, wfs_pairs
