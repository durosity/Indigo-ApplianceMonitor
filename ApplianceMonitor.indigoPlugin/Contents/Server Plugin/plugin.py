#! /usr/bin/env python
# -*- coding: utf-8 -*-
# ApplianceMonitor.py
# Monitors smart plug power usage to detect and track appliance cycles
# Author: Durosity

import indigo
import threading
import time
import json
import os
from datetime import datetime

# ============================================================
# PRESETS
# ============================================================

PRESETS = {
    "washing_machine": {
        "startThreshold":    "10",
        "startDebounceTime": "30",
        "stopThreshold":     "5",
        "stopDebounceTime":  "120",
        "minimumRunTime":    "300",
        "stuckMaxRunTime":   "180",
        "highPowerThreshold":"500",
    },
    "dishwasher": {
        "startThreshold":    "10",
        "startDebounceTime": "30",
        "stopThreshold":     "5",
        "stopDebounceTime":  "120",
        "minimumRunTime":    "300",
        "stuckMaxRunTime":   "240",
        "highPowerThreshold":"1200",
    },
    "tumble_dryer": {
        "startThreshold":    "50",
        "startDebounceTime": "30",
        "stopThreshold":     "20",
        "stopDebounceTime":  "120",
        "minimumRunTime":    "300",
        "stuckMaxRunTime":   "180",
        "highPowerThreshold":"2000",
    },
    "oven": {
        "startThreshold":    "100",
        "startDebounceTime": "10",
        "stopThreshold":     "50",
        "stopDebounceTime":  "60",
        "minimumRunTime":    "60",
        "stuckMaxRunTime":   "300",
        "highPowerThreshold":"2500",
    },
}

# ============================================================
# STATES
# ============================================================

STATE_IDLE      = "idle"
STATE_LEARNING  = "learning"
STATE_RUNNING   = "running"
STATE_FINISHING = "finishing"
STATE_FINISHED  = "finished"
STATE_UNLOADED  = "unloaded"
STATE_STUCK     = "stuck"

# Config fields that only drive the Auto-Learn UI. Changing them must not
# restart device comms, or an in-progress learning session would be lost.
NON_COMM_PROPS = {
    "learnProfileName", "learnDurationMins", "learnStatus",
    "deleteProfileName", "deviceType",
}

LEGACY_PROFILE_FOLDER = "com.durosity.appliancemonitor"

# SQL Logger: states that change every poll during a cycle (or with standby
# power while idle). Only recorded when the device's "Log power history" is on;
# every other state changes at most a few times per cycle and is always recorded.
SQL_METRIC_STATES = {
    "currentPower", "cycleDuration", "cycleEnergyUsed", "peakPower", "matchConfidence",
}


def sql_ignore_list(log_history):
    """Comma-separated sqlLoggerIgnoreStates value, with .ui companions, sorted so it's stable."""
    if log_history:
        return ""
    return ", ".join(name for sid in sorted(SQL_METRIC_STATES) for name in (sid, f"{sid}.ui"))


STATE_IMAGE_MAP = {
    STATE_IDLE:      indigo.kStateImageSel.SensorOff,
    STATE_LEARNING:  indigo.kStateImageSel.SensorOn,
    STATE_RUNNING:   indigo.kStateImageSel.SensorOn,
    STATE_FINISHING: indigo.kStateImageSel.SensorOn,
    STATE_FINISHED:  indigo.kStateImageSel.SensorTripped,
    STATE_UNLOADED:  indigo.kStateImageSel.SensorTripped,
    STATE_STUCK:     indigo.kStateImageSel.Error,
}


# ============================================================
# PLUGIN CLASS
# ============================================================

class Plugin(indigo.PluginBase):

    def __init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs):
        super(Plugin, self).__init__(pluginId, pluginDisplayName, pluginVersion, pluginPrefs)
        self.device_tracking  = {}   # devId -> tracking dict
        self.poll_threads     = {}   # devId -> thread control dict
        self.triggers         = {}   # triggerId -> trigger
        self.learning         = {}   # devId -> learning session dict
        self.profile_cache    = {}   # devId -> profiles dict (cached JSON)

    # ------------------------------------------------------------------ #
    # PROFILE STORAGE                                                      #
    # ------------------------------------------------------------------ #

    def _profiles_dir(self):
        """Return the directory used to persist profile JSON files.

        Lives in Indigo's own Preferences/Plugins folder, named after the plugin ID:
        /Library/Application Support/Perceptive Automation/Indigo <version>/Preferences/Plugins/<pluginId>/
        """
        if getattr(self, "_profiles_path", None):
            return self._profiles_path
        base = indigo.server.getInstallFolderPath()
        path = os.path.join(base, "Preferences", "Plugins", self.pluginId)
        try:
            os.makedirs(path, exist_ok=True)
        except Exception as e:
            self.logger.error(f"Could not create profiles dir {path}: {e}")
        self._profiles_path = path
        return path

    def _migrate_legacy_profiles(self):
        """Move profile files from folders used by v1.1.0 and earlier."""
        new_dir = self._profiles_dir()
        legacy_dirs = [
            os.path.join(indigo.server.getInstallFolderPath(), "Preferences", "Plugins", LEGACY_PROFILE_FOLDER),
            os.path.join(os.path.expanduser("~"), "Preferences", "Plugins", LEGACY_PROFILE_FOLDER),
        ]
        for old_dir in legacy_dirs:
            if not os.path.isdir(old_dir):
                continue
            try:
                for name in os.listdir(old_dir):
                    if not name.endswith("_profiles.json"):
                        continue
                    src = os.path.join(old_dir, name)
                    dst = os.path.join(new_dir, name)
                    if os.path.exists(dst):
                        self.logger.warning(f"Profile file {name} exists in both old and new folders — keeping the new one")
                        continue
                    os.replace(src, dst)
                    self.logger.info(f"Migrated profile file {name} to {new_dir}")
                if not os.listdir(old_dir):
                    os.rmdir(old_dir)
            except Exception as e:
                self.logger.error(f"Could not migrate profiles from {old_dir}: {e}")

    def _profiles_file(self, device_id):
        return os.path.join(self._profiles_dir(), f"device_{device_id}_profiles.json")

    def _load_profiles(self, device_id):
        """Load the profile library for a device. Returns a dict keyed by profile name.
        Cached in memory; the cache is refreshed whenever profiles are saved or deleted."""
        if device_id in self.profile_cache:
            return self.profile_cache[device_id]
        data = {}
        path = self._profiles_file(device_id)
        if os.path.exists(path):
            try:
                with open(path, "r") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    data = loaded
            except Exception as e:
                self.logger.error(f"Could not load profiles for device {device_id}: {e}")
        self.profile_cache[device_id] = data
        return data

    def _save_profiles(self, device_id, profiles):
        path = self._profiles_file(device_id)
        try:
            with open(path, "w") as fh:
                json.dump(profiles, fh, indent=2)
        except Exception as e:
            self.logger.error(f"Could not save profiles for device {device_id}: {e}")
        self.profile_cache[device_id] = profiles

    def _delete_profile(self, device_id, profile_name):
        profiles = self._load_profiles(device_id)
        if profile_name in profiles:
            del profiles[profile_name]
            self._save_profiles(device_id, profiles)
            return True
        return False

    # ------------------------------------------------------------------ #
    # SIGNATURE ANALYSIS                                                   #
    # ------------------------------------------------------------------ #

    def _analyse_trace(self, samples, interval_secs):
        """Analyse a list of [timestamp_offset, power] samples and return a
        signature dict plus suggested threshold values."""
        if not samples:
            return None

        powers   = [s[1] for s in samples]
        times    = [s[0] for s in samples]
        peak     = max(powers)
        avg      = sum(powers) / len(powers)
        duration = times[-1] - times[0] if len(times) > 1 else 0

        # Idle floor — bottom 10% of readings
        sorted_powers = sorted(powers)
        idle_cutoff   = max(1, int(len(sorted_powers) * 0.1))
        idle_floor    = sum(sorted_powers[:idle_cutoff]) / idle_cutoff if idle_cutoff > 0 else 0

        # Active readings — anything above idle_floor + 2W margin
        active_threshold = max(idle_floor + 2, idle_floor * 1.5)
        active_powers    = [p for p in powers if p > active_threshold]
        active_avg       = (sum(active_powers) / len(active_powers)) if active_powers else avg

        # Suggested thresholds
        start_threshold = round(max(idle_floor + 3, idle_floor * 2, 5), 1)
        stop_threshold  = round(max(idle_floor + 1, idle_floor * 1.5, 2), 1)
        high_threshold  = round(max(active_avg * 1.5, peak * 0.5), 0)

        # Longest mid-cycle quiet gap (helps size stop debounce)
        quiet_gaps     = []
        current_gap    = 0
        for p in powers:
            if p <= stop_threshold:
                current_gap += interval_secs
            else:
                if current_gap > 0:
                    quiet_gaps.append(current_gap)
                current_gap = 0
        # Don't count trailing quiet (the appliance finishing)
        longest_mid_gap = max(quiet_gaps[:-1]) if len(quiet_gaps) > 1 else 0
        stop_debounce   = max(60, int(longest_mid_gap * 1.5) + 30)

        # High-power burst count
        in_burst   = False
        bursts     = 0
        for p in powers:
            if p >= high_threshold and not in_burst:
                bursts  += 1
                in_burst = True
            elif p < high_threshold * 0.7:
                in_burst = False

        signature = {
            "duration_secs":    int(duration),
            "peak_power":       round(peak, 1),
            "average_power":    round(avg, 1),
            "active_avg_power": round(active_avg, 1),
            "idle_floor":       round(idle_floor, 1),
            "high_bursts":      bursts,
            "energy_kwh":       round(sum(powers) * interval_secs / 3600.0 / 1000.0, 3),
        }

        thresholds = {
            "startThreshold":     str(start_threshold),
            "stopThreshold":      str(stop_threshold),
            "startDebounceTime":  "30",
            "stopDebounceTime":   str(stop_debounce),
            "minimumRunTime":     str(max(60, int(duration * 0.2))),
            "stuckMaxRunTime":    str(max(60, int(duration / 60 * 1.5))),
            "highPowerThreshold": str(int(high_threshold)),
        }

        return {
            "signature":  signature,
            "thresholds": thresholds,
        }

    def _live_signature(self, samples, interval_secs):
        """Compute a partial signature for the cycle so far (used during matching)."""
        if not samples:
            return None
        powers   = [s[1] for s in samples]
        times    = [s[0] for s in samples]
        return {
            "duration_secs":  times[-1] - times[0] if len(times) > 1 else 0,
            "peak_power":     max(powers),
            "average_power":  sum(powers) / len(powers),
            "energy_kwh":     sum(powers) * interval_secs / 3600.0 / 1000.0,
            "samples_count":  len(powers),
        }

    def _score_profile_match(self, live_sig, profile_sig, elapsed_secs):
        """Score how well the live signature matches a profile, at the current elapsed time.
        Higher score = better match. Returns a float in roughly 0.0–1.0."""
        if not live_sig or not profile_sig:
            return 0.0

        # If we've exceeded the profile's known duration by more than 20%, it's probably not this profile
        profile_duration = profile_sig.get("duration_secs", 0)
        if profile_duration > 0 and elapsed_secs > profile_duration * 1.2:
            return 0.0

        # How far through the profile we'd be at this elapsed time (0.0 to 1.0)
        progress = min(1.0, elapsed_secs / profile_duration) if profile_duration > 0 else 0.5

        # Compare peak power so far — live peak should be approaching profile peak
        live_peak    = live_sig.get("peak_power", 0)
        profile_peak = profile_sig.get("peak_power", 1)
        if profile_peak <= 0:
            peak_score = 0.5
        else:
            # Live peak shouldn't exceed profile peak by much
            ratio = live_peak / profile_peak
            if ratio > 1.3:
                peak_score = max(0.0, 2.0 - ratio)
            else:
                peak_score = min(1.0, ratio / max(0.3, progress))

        # Compare average power — should roughly track profile average
        live_avg    = live_sig.get("average_power", 0)
        profile_avg = profile_sig.get("average_power", 1)
        if profile_avg <= 0:
            avg_score = 0.5
        else:
            ratio = live_avg / profile_avg
            avg_score = max(0.0, 1.0 - abs(1.0 - ratio))

        # Compare energy used so far — should be in proportion to progress
        live_energy    = live_sig.get("energy_kwh", 0)
        profile_energy = profile_sig.get("energy_kwh", 0)
        if profile_energy <= 0:
            energy_score = 0.5
        else:
            expected_energy = profile_energy * progress
            if expected_energy <= 0:
                energy_score = 0.5
            else:
                ratio        = live_energy / expected_energy
                energy_score = max(0.0, 1.0 - abs(1.0 - ratio) / 2.0)

        # Weighted overall score
        score = (peak_score * 0.4) + (avg_score * 0.3) + (energy_score * 0.3)
        return min(1.0, max(0.0, score))

    def _match_profiles(self, device, tracking):
        """Run a live match against all profiles and update tracking with the best match."""
        device_id = device.id
        profiles  = self._load_profiles(device_id)
        if not profiles:
            return None, 0.0

        samples       = tracking.get("cycle_samples", [])
        interval      = int(device.pluginProps.get("pollInterval", "10"))
        live_sig      = self._live_signature(samples, interval)
        if not live_sig:
            return None, 0.0

        elapsed = live_sig["duration_secs"]
        scores  = {}
        for name, profile in profiles.items():
            sig             = profile.get("signature", {})
            scores[name]    = self._score_profile_match(live_sig, sig, elapsed)

        if not scores:
            return None, 0.0

        # Best match
        best_name  = max(scores, key=scores.get)
        best_score = scores[best_name]

        # Confidence — gap between best and second-best
        sorted_scores = sorted(scores.values(), reverse=True)
        if len(sorted_scores) >= 2:
            gap        = sorted_scores[0] - sorted_scores[1]
            confidence = min(1.0, best_score * (0.5 + gap))
        else:
            confidence = best_score

        return best_name, round(confidence, 2)

    def _envelope_thresholds(self, device):
        """Return permissive thresholds derived from all profiles (or fall back to props)."""
        profiles = self._load_profiles(device.id)
        props    = device.pluginProps

        if not profiles:
            return {
                "startThreshold":    float(props.get("startThreshold",    "10")),
                "stopThreshold":     float(props.get("stopThreshold",     "5")),
                "startDebounceTime": float(props.get("startDebounceTime", "30")),
                "stopDebounceTime":  float(props.get("stopDebounceTime",  "120")),
                "minimumRunTime":    float(props.get("minimumRunTime",    "300")),
                "stuckMaxRunTime":   float(props.get("stuckMaxRunTime",   "180")),
                "highPowerThreshold":float(props.get("highPowerThreshold","500")),
            }

        # Build permissive envelope across all profiles
        starts    = []
        stops     = []
        sdebounce = []
        edebounce = []
        minrun    = []
        stuck     = []
        highs     = []

        for profile in profiles.values():
            t = profile.get("thresholds", {})
            try: starts.append(float(t.get("startThreshold",    props.get("startThreshold",    "10"))))
            except: pass
            try: stops.append(float(t.get("stopThreshold",     props.get("stopThreshold",     "5"))))
            except: pass
            try: sdebounce.append(float(t.get("startDebounceTime", props.get("startDebounceTime", "30"))))
            except: pass
            try: edebounce.append(float(t.get("stopDebounceTime",  props.get("stopDebounceTime",  "120"))))
            except: pass
            try: minrun.append(float(t.get("minimumRunTime",    props.get("minimumRunTime",    "300"))))
            except: pass
            try: stuck.append(float(t.get("stuckMaxRunTime",   props.get("stuckMaxRunTime",   "180"))))
            except: pass
            try: highs.append(float(t.get("highPowerThreshold",props.get("highPowerThreshold","500"))))
            except: pass

        return {
            "startThreshold":     min(starts)    if starts    else float(props.get("startThreshold",    "10")),
            "stopThreshold":      min(stops)     if stops     else float(props.get("stopThreshold",     "5")),
            "startDebounceTime":  min(sdebounce) if sdebounce else float(props.get("startDebounceTime", "30")),
            "stopDebounceTime":   max(edebounce) if edebounce else float(props.get("stopDebounceTime",  "120")),
            "minimumRunTime":     min(minrun)    if minrun    else float(props.get("minimumRunTime",    "300")),
            "stuckMaxRunTime":    max(stuck)     if stuck     else float(props.get("stuckMaxRunTime",   "180")),
            "highPowerThreshold": max(highs)     if highs     else float(props.get("highPowerThreshold","500")),
        }

    # ------------------------------------------------------------------ #
    # PLUGIN LIFECYCLE                                                     #
    # ------------------------------------------------------------------ #

    def startup(self):
        self.logger.info(f"ApplianceMonitor v{self.pluginVersion} starting up")
        self._migrate_legacy_profiles()

    def shutdown(self):
        self.logger.info("ApplianceMonitor shutting down")

    # ------------------------------------------------------------------ #
    # DEBUG LOGGING                                                        #
    # ------------------------------------------------------------------ #

    def log_debug(self, message, device=None):
        debug = False
        if device:
            debug = device.pluginProps.get("debugLogging", False)
        if debug:
            self.logger.info(f"[DEBUG] {message}")

    # ------------------------------------------------------------------ #
    # DEVICE LIFECYCLE                                                     #
    # ------------------------------------------------------------------ #

    def deviceStartComm(self, device):
        self.logger.info(f"Starting monitoring: {device.name}")

        tracking = {
            "state":                 STATE_IDLE,
            "start_debounce_start":  None,
            "stop_debounce_start":   None,
            "cycle_start_time":      None,
            "energy_accumulator":    0.0,
            "peak_power":            0.0,
            "long_run_alert_sent":   False,
            "unload_reminder_sent":  False,
            "finished_time":         None,
            "stuck_alert_sent":      False,
            "last_power":            0.0,
            "cycle_samples":         [],     # list of (elapsed_secs, power) tuples for matching
            "matched_profile":       "",
            "match_confidence":      0.0,
            "match_check_counter":   0,
        }
        self.device_tracking[device.id] = tracking

        self._restore_tracking_state(device, tracking)
        self._apply_sql_logger_props(device)

        # Start background poll thread
        self._start_poll_thread(device)

    def _apply_sql_logger_props(self, device):
        """Keep per-poll states out of the SQL Logger history unless the device's
        "Log power history" option is on. Only writes when the value changes."""
        try:
            wanted = sql_ignore_list(bool(device.pluginProps.get("logHistory", False)))
            props  = device.sharedProps
            if props.get("sqlLoggerIgnoreStates", "") != wanted:
                props["sqlLoggerIgnoreStates"] = wanted
                device.replaceSharedPropsOnServer(props)
                self.log_debug(f"  {device.name}: updated SQL Logger exclusions", device)
        except Exception as e:
            self.logger.error(f"  {device.name}: couldn't set SQL Logger exclusions — {e}")

    def _restore_tracking_state(self, device, tracking):
        """Rebuild in-memory tracking from the device's persisted states after a
        plugin restart or a device comms restart (e.g. after editing its config)."""
        current_state = device.states.get("applianceState", "")
        now           = datetime.now()

        if current_state == STATE_LEARNING:
            if device.id in self.learning:
                # Comms restarted (config saved) while learning — keep recording
                tracking["state"] = STATE_LEARNING
                self.logger.info(f"  {device.name}: learning session continues")
                return
            self.logger.warning(f"  {device.name}: learning was interrupted by a restart, resetting to idle")
            current_state = STATE_IDLE

        if current_state in (STATE_RUNNING, STATE_FINISHING):
            start_str = device.states.get("cycleStartTime", "")
            try:
                start = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S")
            except (TypeError, ValueError):
                start = None
            if start is None:
                self.logger.warning(f"  {device.name}: was {current_state} but the cycle start time is unknown — resetting to idle")
                current_state = STATE_IDLE
            else:
                tracking["state"]              = current_state
                tracking["cycle_start_time"]   = start
                tracking["energy_accumulator"] = float(device.states.get("cycleEnergyUsed", 0.0) or 0.0) * 1000.0
                tracking["peak_power"]         = float(device.states.get("peakPower", 0.0) or 0.0)
                tracking["matched_profile"]    = device.states.get("activeProfile", "") or ""
                if current_state == STATE_FINISHING:
                    tracking["stop_debounce_start"] = now
                # Don't repeat alerts that may already have fired before the restart
                elapsed = (now - start).total_seconds()
                props   = device.pluginProps
                try:
                    tracking["long_run_alert_sent"] = elapsed >= float(props.get("longRunningMinutes", "120")) * 60
                except (TypeError, ValueError):
                    pass
                self.logger.info(f"  {device.name}: resuming {current_state} cycle started {start_str} (sample history was not kept)")
                return

        if current_state in (STATE_FINISHED, STATE_UNLOADED, STATE_STUCK):
            tracking["state"]                = current_state
            tracking["finished_time"]        = now
            tracking["unload_reminder_sent"] = True   # never re-fire after a restart
            tracking["stuck_alert_sent"]     = current_state == STATE_STUCK
            return

        # Idle, unknown or reset — start clean
        tracking["state"] = STATE_IDLE
        self._set_device_state(device, STATE_IDLE, 0.0)
        device.updateStatesOnServer([
            {"key": "cycleStartTime",  "value": ""},
            {"key": "cycleDuration",   "value": 0.0},
            {"key": "cycleEnergyUsed", "value": 0.0},
            {"key": "peakPower",       "value": 0.0},
        ])

    def didDeviceCommPropertyChange(self, origDev, newDev):
        """Only restart comms when a setting other than the Auto-Learn UI fields changed."""
        orig = dict(origDev.pluginProps)
        new  = dict(newDev.pluginProps)
        keys = (set(orig) | set(new)) - NON_COMM_PROPS
        return any(orig.get(k) != new.get(k) for k in keys)

    def deviceStopComm(self, device):
        self.logger.info(f"Stopping monitoring: {device.name}")
        if device.id in self.poll_threads:
            self.poll_threads[device.id]["stop"] = True
        self.device_tracking.pop(device.id, None)
        self.profile_cache.pop(device.id, None)

    def actionControlSensor(self, action, device):
        if action.sensorAction == indigo.kSensorAction.RequestStatus:
            self.logger.info(f"{device.name}: Status request — current state: {device.states.get('applianceState', 'unknown')}")

    # ------------------------------------------------------------------ #
    # TRIGGER LIFECYCLE                                                    #
    # ------------------------------------------------------------------ #

    def triggerStartProcessing(self, trigger):
        self.triggers[trigger.id] = trigger

    def triggerStopProcessing(self, trigger):
        self.triggers.pop(trigger.id, None)

    def _fire_trigger(self, event_id, device_id):
        for trigger in self.triggers.values():
            if trigger.pluginTypeId == event_id:
                trigger_dev_id = trigger.pluginProps.get("monitoredDeviceId", "")
                if trigger_dev_id == str(device_id) or trigger_dev_id == "":
                    indigo.trigger.execute(trigger)

    # ------------------------------------------------------------------ #
    # POLL THREAD MANAGEMENT                                               #
    # ------------------------------------------------------------------ #

    def _start_poll_thread(self, device):
        if device.id in self.poll_threads:
            self.poll_threads[device.id]["stop"] = True
            time.sleep(0.5)

        thread_control            = {"stop": False}
        self.poll_threads[device.id] = thread_control

        thread        = threading.Thread(target=self._poll_loop, args=(device.id,))
        thread.daemon = True
        thread.start()

    def _poll_loop(self, device_id):
        try:
            self.log_debug(f"Poll loop started for {indigo.devices[device_id].name}", indigo.devices[device_id])
        except Exception:
            pass

        while True:
            if device_id not in self.poll_threads:
                break
            if self.poll_threads[device_id]["stop"]:
                break

            try:
                device   = indigo.devices[device_id]
                tracking = self.device_tracking.get(device_id)
                if tracking is not None:
                    interval = int(device.pluginProps.get("pollInterval", "10"))
                    self._poll_device(device, tracking, interval)
            except Exception as e:
                self.logger.error(f"Error in poll loop for device {device_id}: {e}")

            try:
                device   = indigo.devices[device_id]
                interval = int(device.pluginProps.get("pollInterval", "10"))
            except Exception:
                interval = 10

            time.sleep(interval)

    # ------------------------------------------------------------------ #
    # CORE POLL                                                            #
    # ------------------------------------------------------------------ #

    def _poll_device(self, device, tracking, interval_secs):
        props           = device.pluginProps
        power_device_id = props.get("powerDeviceId", "")
        power_state_key = props.get("powerStateKey", "curEnergyLevel")

        if not power_device_id:
            return

        try:
            power_dev     = indigo.devices[int(power_device_id)]
            raw_power     = power_dev.states.get(power_state_key)
            if raw_power is None:
                return
            current_power = float(raw_power)
        except Exception as e:
            self.logger.error(f"  {device.name}: error reading power — {e}")
            return

        tracking["last_power"] = current_power

        # Learning mode — record samples until duration elapsed
        if tracking["state"] == STATE_LEARNING:
            self._handle_learning(device, tracking, current_power, interval_secs)
            device.updateStateOnServer("currentPower", round(current_power, 1))
            return

        # Accumulate energy and peak if cycle is active
        state = tracking["state"]
        if state in (STATE_RUNNING, STATE_FINISHING):
            tracking["energy_accumulator"] += (current_power * interval_secs) / 3600.0
            if current_power > tracking["peak_power"]:
                tracking["peak_power"] = current_power

            # Record sample for matching (cap at ~3 hours of data at 10s interval = 1080 samples)
            if tracking["cycle_start_time"] is not None:
                elapsed = (datetime.now() - tracking["cycle_start_time"]).total_seconds()
                if len(tracking["cycle_samples"]) < 1500:
                    tracking["cycle_samples"].append((int(elapsed), round(current_power, 1)))

            # Run matching every 6 polls (~once per minute at 10s interval)
            tracking["match_check_counter"] += 1
            if tracking["match_check_counter"] >= 6:
                tracking["match_check_counter"] = 0
                self._update_profile_match(device, tracking)

        # Update live cycle states during a running cycle
        if state in (STATE_RUNNING, STATE_FINISHING) and props.get("trackStats", True):
            self._update_live_cycle_states(device, tracking)

        # Always update current power
        device.updateStateOnServer("currentPower", round(current_power, 1))

        # Run state machine
        self._state_machine(device, tracking, current_power, props)

    def _update_profile_match(self, device, tracking):
        """Run continuous matching against learned profiles and update device state."""
        best_name, confidence = self._match_profiles(device, tracking)
        if best_name is None:
            return

        previous = tracking.get("matched_profile", "")
        if best_name != previous:
            self.log_debug(
                f"  {device.name}: profile match changed from "
                f"'{previous}' to '{best_name}' (confidence {confidence:.2f})",
                device,
            )
            tracking["matched_profile"] = best_name
            device.updateStateOnServer("activeProfile", best_name)
            self._fire_trigger("profileMatched", device.id)

        tracking["match_confidence"] = confidence
        device.updateStateOnServer("matchConfidence", confidence)

    def _handle_learning(self, device, tracking, power, interval_secs):
        """Record a sample during learning mode and stop when duration is reached."""
        session = self.learning.get(device.id)
        if not session:
            # Session lost — abort learning
            self.logger.warning(f"  {device.name}: learning session lost, aborting")
            self._abort_learning(device, tracking)
            return

        start_time = session["start_time"]
        elapsed    = (datetime.now() - start_time).total_seconds()
        duration   = session["duration_secs"]

        session["samples"].append((int(elapsed), round(power, 1)))

        # Log progress every minute
        last_log_min = session.get("last_log_min", -1)
        current_min  = int(elapsed / 60)
        if current_min != last_log_min and current_min > 0:
            remaining = max(0, int((duration - elapsed) / 60))
            self.logger.info(
                f"  {device.name}: learning… {current_min} min elapsed, "
                f"{remaining} min remaining, current {power:.1f}W"
            )
            session["last_log_min"] = current_min

        if elapsed >= duration:
            self._finish_learning(device, tracking)

    # ------------------------------------------------------------------ #
    # STATE MACHINE                                                        #
    # ------------------------------------------------------------------ #

    def _state_machine(self, device, tracking, power, props):
        state = tracking["state"]

        # Use permissive envelope across all profiles (or fall back to device props if none)
        envelope         = self._envelope_thresholds(device)
        start_threshold  = envelope["startThreshold"]
        start_debounce   = envelope["startDebounceTime"]
        stop_threshold   = envelope["stopThreshold"]
        stop_debounce    = envelope["stopDebounceTime"]
        minimum_run_time = envelope["minimumRunTime"]
        now              = datetime.now()

        if   state == STATE_IDLE:
            self._handle_idle(device, tracking, power, start_threshold, start_debounce, now)
        elif state == STATE_RUNNING:
            self._handle_running(device, tracking, power, stop_threshold, stop_debounce, minimum_run_time, now, props, envelope)
        elif state == STATE_FINISHING:
            self._handle_finishing(device, tracking, power, stop_threshold, stop_debounce, now, props)
        elif state in (STATE_FINISHED, STATE_UNLOADED):
            self._handle_finished_or_unloaded(device, tracking, now, props)
            # A new cycle can start without returning to idle first: after unloading
            # (door left open to air), or straight from Finished when there's no door
            # sensor. With a door sensor, Finished waits for the door so post-cycle
            # activity (e.g. a dryer's anti-crease tumbles) isn't seen as a new cycle.
            door_sensor = props.get("doorSensorEnabled", False)
            if tracking["state"] == STATE_UNLOADED or \
               (tracking["state"] == STATE_FINISHED and not door_sensor):
                self._handle_idle(device, tracking, power, start_threshold, start_debounce, now)
        elif state == STATE_STUCK:
            self._handle_stuck(device, tracking, power, stop_threshold)

    # ------------------------------------------------------------------ #
    # STATE HANDLERS                                                       #
    # ------------------------------------------------------------------ #

    def _handle_idle(self, device, tracking, power, start_threshold, start_debounce, now):
        if power >= start_threshold:
            if tracking["start_debounce_start"] is None:
                tracking["start_debounce_start"] = now
                self.log_debug(f"  {device.name}: power above start threshold ({power:.1f}W) — debouncing", device)
            elif (now - tracking["start_debounce_start"]).total_seconds() >= start_debounce:
                self._transition_to_running(device, tracking, now)
        else:
            if tracking["start_debounce_start"] is not None:
                self.log_debug(f"  {device.name}: power dropped during start debounce — resetting", device)
            tracking["start_debounce_start"] = None

    def _handle_running(self, device, tracking, power, stop_threshold, stop_debounce, minimum_run_time, now, props, envelope):
        elapsed = (now - tracking["cycle_start_time"]).total_seconds() if tracking["cycle_start_time"] else 0

        # Long running alert
        if props.get("enableLongRunningAlert", False) and not tracking["long_run_alert_sent"]:
            long_run_minutes = float(props.get("longRunningMinutes", "120"))
            if elapsed >= long_run_minutes * 60:
                self.logger.info(f"  {device.name}: long running alert — cycle running for {elapsed/60:.0f} minutes")
                self._fire_trigger("longRunningAlert", device.id)
                tracking["long_run_alert_sent"] = True

        # Stuck detection — use envelope's longest stuck time (most permissive)
        if props.get("enableStuckDetection", False) and not tracking["stuck_alert_sent"]:
            stuck_max_minutes = envelope["stuckMaxRunTime"]
            try:
                # The user's own setting always applies; learned profiles can only lengthen it
                stuck_max_minutes = max(stuck_max_minutes, float(props.get("stuckMaxRunTime", "180")))
            except (TypeError, ValueError):
                pass
            if elapsed >= stuck_max_minutes * 60:
                self.logger.warning(f"  {device.name}: stuck — running for {elapsed/60:.0f} minutes (max: {stuck_max_minutes:.0f})")
                tracking["state"]            = STATE_STUCK
                tracking["stuck_alert_sent"] = True
                self._set_device_state(device, STATE_STUCK, tracking["last_power"])
                self._fire_trigger("stuckDetected", device.id)
                return

        # Power drop — move to finishing
        if power <= stop_threshold:
            if elapsed >= minimum_run_time:
                tracking["state"]               = STATE_FINISHING
                tracking["stop_debounce_start"] = now
                self._set_device_state(device, STATE_FINISHING, power)
                self.log_debug(f"  {device.name}: power dropped below stop threshold ({power:.1f}W) — waiting for stop debounce", device)
            else:
                self.log_debug(f"  {device.name}: power dropped but minimum run time not met ({elapsed:.0f}s / {minimum_run_time:.0f}s) — ignoring", device)
        else:
            tracking["stop_debounce_start"] = None

        # High/low sub-state — prefer matched profile's high threshold, fall back to envelope
        if props.get("enableHighLowStates", False):
            high_threshold = envelope["highPowerThreshold"]
            matched_name   = tracking.get("matched_profile", "")
            if matched_name:
                profiles = self._load_profiles(device.id)
                if matched_name in profiles:
                    try:
                        high_threshold = float(profiles[matched_name].get("thresholds", {}).get("highPowerThreshold", high_threshold))
                    except (TypeError, ValueError):
                        pass
            device.updateStateOnServer("runningHigh", power >= high_threshold)

    def _handle_finishing(self, device, tracking, power, stop_threshold, stop_debounce, now, props):
        # Power recovered — back to running
        if power > stop_threshold:
            self.log_debug(f"  {device.name}: power recovered during stop debounce ({power:.1f}W) — back to running", device)
            tracking["state"]               = STATE_RUNNING
            tracking["stop_debounce_start"] = None
            self._set_device_state(device, STATE_RUNNING, power)
            return

        # Debounce complete — cycle finished
        if tracking["stop_debounce_start"] and \
           (now - tracking["stop_debounce_start"]).total_seconds() >= stop_debounce:
            self._transition_to_finished(device, tracking, now, props)

    def _handle_finished_or_unloaded(self, device, tracking, now, props):
        # Unload reminder
        if props.get("enableUnloadReminder", False) and \
           not tracking["unload_reminder_sent"] and \
           tracking["finished_time"] and \
           tracking["state"] == STATE_FINISHED:
            reminder_mins = float(props.get("unloadReminderMinutes", "30"))
            if (now - tracking["finished_time"]).total_seconds() >= reminder_mins * 60:
                self.logger.info(f"  {device.name}: unload reminder — cycle finished {reminder_mins:.0f} minutes ago")
                self._fire_trigger("unloadReminder", device.id)
                tracking["unload_reminder_sent"] = True

        # Door sensor monitoring
        if not props.get("doorSensorEnabled", False):
            return

        door_dev_id    = props.get("doorSensorDeviceId", "")
        door_state_key = props.get("doorSensorStateKey", "onOffState")
        door_open_val  = props.get("doorOpenValue",      "true")

        if not door_dev_id:
            return

        try:
            door_dev   = indigo.devices[int(door_dev_id)]
            door_value = str(door_dev.states.get(door_state_key, ""))
        except Exception as e:
            self.logger.error(f"  {device.name}: error reading door sensor — {e}")
            return

        door_is_open = door_value.lower() == door_open_val.lower()
        device.updateStateOnServer("doorIsOpen", door_is_open)

        if tracking["state"] == STATE_FINISHED and door_is_open:
            self.logger.info(f"  {device.name}: door opened — marking as unloaded")
            tracking["state"]                = STATE_UNLOADED
            tracking["unload_reminder_sent"] = True
            self._set_device_state(device, STATE_UNLOADED, tracking["last_power"])
            self._fire_trigger("doorOpened", device.id)

        elif tracking["state"] == STATE_UNLOADED and not door_is_open:
            self.logger.info(f"  {device.name}: door closed after unloading — returning to idle")
            self._transition_to_idle(device, tracking)

    def _handle_stuck(self, device, tracking, power, stop_threshold):
        # Auto-recover from stuck if power drops to idle level
        if power <= stop_threshold:
            self.logger.info(f"  {device.name}: power dropped from stuck state — recovering to idle")
            self._transition_to_idle(device, tracking)

    # ------------------------------------------------------------------ #
    # STATE TRANSITIONS                                                    #
    # ------------------------------------------------------------------ #

    def _transition_to_running(self, device, tracking, now):
        self.logger.info(f"  {device.name}: cycle started")

        tracking["state"]                = STATE_RUNNING
        tracking["cycle_start_time"]     = now
        tracking["energy_accumulator"]   = 0.0
        tracking["peak_power"]           = 0.0
        tracking["start_debounce_start"] = None
        tracking["stop_debounce_start"]  = None
        tracking["long_run_alert_sent"]  = False
        tracking["stuck_alert_sent"]     = False
        tracking["unload_reminder_sent"] = False
        tracking["finished_time"]        = None
        tracking["cycle_samples"]        = []
        tracking["matched_profile"]      = ""
        tracking["match_confidence"]     = 0.0
        tracking["match_check_counter"]  = 0

        self._set_device_state(device, STATE_RUNNING, tracking["last_power"])
        device.updateStatesOnServer([
            {"key": "cycleStartTime",   "value": now.strftime("%Y-%m-%d %H:%M:%S")},
            {"key": "peakPower",        "value": 0.0},
            {"key": "cycleEnergyUsed",  "value": 0.0},
            {"key": "cycleDuration",    "value": 0.0},
            {"key": "activeProfile",    "value": ""},
            {"key": "matchConfidence",  "value": 0.0},
        ])

        self._fire_trigger("cycleStarted", device.id)

    def _transition_to_finished(self, device, tracking, now, props):
        cycle_start   = tracking["cycle_start_time"] or now
        duration_mins = (now - cycle_start).total_seconds() / 60.0
        energy_kwh    = tracking["energy_accumulator"] / 1000.0
        peak_power    = tracking["peak_power"]
        matched       = tracking.get("matched_profile", "")
        confidence    = tracking.get("match_confidence", 0.0)

        profile_info = f", profile '{matched}' (confidence {confidence:.2f})" if matched else ""
        self.logger.info(
            f"  {device.name}: cycle complete — "
            f"{duration_mins:.1f} min, {energy_kwh:.3f} kWh, peak {peak_power:.0f}W{profile_info}"
        )

        try:
            cycle_count = int(device.states.get("cycleCount", 0)) + 1
        except Exception:
            cycle_count = 1

        tracking["state"]               = STATE_FINISHED
        tracking["finished_time"]       = now
        tracking["stop_debounce_start"] = None
        tracking["unload_reminder_sent"]= False

        device.updateStatesOnServer([
            {"key": "applianceState",    "value": STATE_FINISHED},
            {"key": "cycleStartTime",    "value": ""},
            {"key": "cycleDuration",     "value": round(duration_mins, 1)},
            {"key": "cycleEnergyUsed",   "value": round(energy_kwh, 3)},
            {"key": "peakPower",         "value": round(peak_power, 1)},
            {"key": "lastCycleDate",     "value": now.strftime("%Y-%m-%d %H:%M")},
            {"key": "lastCycleDuration", "value": round(duration_mins, 1)},
            {"key": "lastCycleEnergy",   "value": round(energy_kwh, 3)},
            {"key": "lastCyclePeak",     "value": round(peak_power, 1)},
            {"key": "lastCycleProfile",  "value": matched},
            {"key": "cycleCount",        "value": cycle_count},
        ])
        device.updateStateImageOnServer(STATE_IMAGE_MAP[STATE_FINISHED])

        self._fire_trigger("cycleComplete", device.id)

    def _transition_to_idle(self, device, tracking):
        self.logger.info(f"  {device.name}: returning to idle")

        tracking["state"]                = STATE_IDLE
        tracking["cycle_start_time"]     = None
        tracking["energy_accumulator"]   = 0.0
        tracking["peak_power"]           = 0.0
        tracking["start_debounce_start"] = None
        tracking["stop_debounce_start"]  = None
        tracking["long_run_alert_sent"]  = False
        tracking["stuck_alert_sent"]     = False
        tracking["unload_reminder_sent"] = False
        tracking["finished_time"]        = None

        self._set_device_state(device, STATE_IDLE, 0.0)
        device.updateStatesOnServer([
            {"key": "cycleDuration",   "value": 0.0},
            {"key": "cycleEnergyUsed", "value": 0.0},
            {"key": "cycleStartTime",  "value": ""},
        ])

        self._fire_trigger("backToIdle", device.id)

    # ------------------------------------------------------------------ #
    # STATE HELPERS                                                        #
    # ------------------------------------------------------------------ #

    def _set_device_state(self, device, state, power):
        device.updateStateOnServer("applianceState", state)
        device.updateStateOnServer("currentPower",   round(power, 1))
        device.updateStateImageOnServer(STATE_IMAGE_MAP.get(state, indigo.kStateImageSel.SensorOff))

    def _update_live_cycle_states(self, device, tracking):
        if not tracking["cycle_start_time"]:
            return
        elapsed_mins = (datetime.now() - tracking["cycle_start_time"]).total_seconds() / 60.0
        energy_kwh   = tracking["energy_accumulator"] / 1000.0
        device.updateStatesOnServer([
            {"key": "cycleDuration",   "value": round(elapsed_mins, 1)},
            {"key": "cycleEnergyUsed", "value": round(energy_kwh, 3)},
            {"key": "peakPower",       "value": round(tracking["peak_power"], 1)},
        ])



    # ------------------------------------------------------------------ #
    # CONFIG UI CALLBACKS                                                  #
    # ------------------------------------------------------------------ #

    def preset_selected(self, valuesDict, typeId, devId):
        preset = valuesDict.get("deviceType", "")
        if preset in PRESETS:
            for key, val in PRESETS[preset].items():
                valuesDict[key] = val
            self.logger.info(f"  Loaded preset: {preset}")
        return valuesDict

    # ------------------------------------------------------------------ #
    # LEARNING CALLBACKS                                                   #
    # ------------------------------------------------------------------ #

    def start_learning(self, valuesDict, typeId, devId):
        """Begin a learning session for this device. Triggered by the 'Start Learning' button."""
        errors = indigo.Dict()

        profile_name = (valuesDict.get("learnProfileName", "") or "").strip()
        if not profile_name:
            errors["learnProfileName"] = "Please give the profile a name (e.g. 'Cottons 60')."

        try:
            duration_mins = float(valuesDict.get("learnDurationMins", "0"))
            if duration_mins <= 0:
                errors["learnDurationMins"] = "Duration must be greater than zero."
        except (TypeError, ValueError):
            errors["learnDurationMins"] = "Must be a number."

        if not valuesDict.get("powerDeviceId"):
            errors["powerDeviceId"] = "Select a power device before learning."

        power_state_key = valuesDict.get("powerStateKey", "")
        if not power_state_key or power_state_key == "-":
            errors["powerStateKey"] = "Select a power state key before learning."

        if errors:
            valuesDict["learnStatus"] = "Please fix the errors above before starting."
            return (valuesDict, errors)

        # Save the current valuesDict to plugin props so the poll loop picks up the right power device
        try:
            device = indigo.devices[int(devId)]
        except Exception as e:
            self.logger.error(f"start_learning: could not load device {devId}: {e}")
            return valuesDict

        new_props = device.pluginProps
        new_props["powerDeviceId"]  = valuesDict.get("powerDeviceId", "")
        new_props["powerStateKey"]  = valuesDict.get("powerStateKey", "")
        new_props["pollInterval"]   = valuesDict.get("pollInterval", "10")
        device.replacePluginPropsOnServer(new_props)

        tracking = self.device_tracking.get(int(devId))
        if tracking is None:
            valuesDict["learnStatus"] = "Device is not yet active. Save the config and reopen to learn."
            return valuesDict

        # Create the learning session
        duration_secs = int(duration_mins * 60)
        self.learning[int(devId)] = {
            "profile_name":  profile_name,
            "start_time":    datetime.now(),
            "duration_secs": duration_secs,
            "samples":       [],
            "last_log_min":  -1,
        }
        tracking["state"] = STATE_LEARNING
        self._set_device_state(device, STATE_LEARNING, tracking.get("last_power", 0.0))

        self.logger.info(
            f"  {device.name}: learning started — profile '{profile_name}', "
            f"duration {duration_mins:.0f} min. Run the appliance cycle now."
        )

        valuesDict["learnStatus"] = (
            f"Learning '{profile_name}' for {duration_mins:.0f} minutes. "
            f"Start the appliance now. The device state will be 'learning' until done."
        )
        return valuesDict

    def cancel_learning(self, valuesDict, typeId, devId):
        """Cancel the in-progress learning session without saving."""
        tracking = self.device_tracking.get(int(devId))
        try:
            device = indigo.devices[int(devId)]
        except Exception:
            device = None
        if tracking and device:
            self._abort_learning(device, tracking)
            valuesDict["learnStatus"] = "Learning cancelled. No profile was saved."
        else:
            valuesDict["learnStatus"] = "No active learning session to cancel."
        return valuesDict

    def _abort_learning(self, device, tracking):
        self.learning.pop(device.id, None)
        tracking["state"] = STATE_IDLE
        self._set_device_state(device, STATE_IDLE, tracking.get("last_power", 0.0))
        self.logger.info(f"  {device.name}: learning aborted")

    def _finish_learning(self, device, tracking):
        """Analyse the recorded trace, save the profile, and return to idle."""
        session = self.learning.pop(device.id, None)
        if not session:
            self._abort_learning(device, tracking)
            return

        samples       = session["samples"]
        profile_name  = session["profile_name"]
        interval_secs = int(device.pluginProps.get("pollInterval", "10"))

        if not samples:
            self.logger.warning(f"  {device.name}: learning finished but no samples were collected")
            tracking["state"] = STATE_IDLE
            self._set_device_state(device, STATE_IDLE, tracking.get("last_power", 0.0))
            return

        analysis = self._analyse_trace(samples, interval_secs)
        if not analysis:
            self.logger.warning(f"  {device.name}: could not analyse learning trace")
            tracking["state"] = STATE_IDLE
            self._set_device_state(device, STATE_IDLE, tracking.get("last_power", 0.0))
            return

        # Save profile
        profiles = self._load_profiles(device.id)
        profiles[profile_name] = {
            "name":           profile_name,
            "learned_at":     datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "interval_secs":  interval_secs,
            "signature":      analysis["signature"],
            "thresholds":     analysis["thresholds"],
            "raw_samples":    samples,
        }
        self._save_profiles(device.id, profiles)

        sig = analysis["signature"]
        self.logger.info(
            f"  {device.name}: learning complete — profile '{profile_name}' saved. "
            f"Duration {sig['duration_secs']/60:.1f} min, peak {sig['peak_power']:.0f}W, "
            f"avg {sig['average_power']:.0f}W, {sig['high_bursts']} high-power bursts, "
            f"{sig['energy_kwh']:.3f} kWh."
        )
        self.logger.info(
            f"  {device.name}: suggested thresholds — "
            f"start {analysis['thresholds']['startThreshold']}W, "
            f"stop {analysis['thresholds']['stopThreshold']}W, "
            f"stop debounce {analysis['thresholds']['stopDebounceTime']}s, "
            f"high {analysis['thresholds']['highPowerThreshold']}W."
        )

        tracking["state"] = STATE_IDLE
        self._set_device_state(device, STATE_IDLE, tracking.get("last_power", 0.0))
        self._fire_trigger("profileLearned", device.id)

    def list_profiles_for_menu(self, filter="", valuesDict=None, typeId="", targetId=0):
        """Dynamic list of saved profiles for the delete dropdown."""
        result = [("-", "-- Select a profile --")]
        if not targetId:
            return result
        profiles = self._load_profiles(int(targetId))
        for name in sorted(profiles.keys()):
            sig          = profiles[name].get("signature", {})
            duration_min = sig.get("duration_secs", 0) / 60
            result.append((name, f"{name}  ({duration_min:.0f} min, {sig.get('peak_power', 0):.0f}W peak)"))
        return result

    def delete_selected_profile(self, valuesDict, typeId, devId):
        profile_name = valuesDict.get("deleteProfileName", "")
        if not profile_name or profile_name == "-":
            valuesDict["learnStatus"] = "Pick a profile from the list first."
            return valuesDict
        if self._delete_profile(int(devId), profile_name):
            self.logger.info(f"  Deleted profile '{profile_name}' for device {devId}")
            valuesDict["learnStatus"] = f"Deleted profile '{profile_name}'."
            valuesDict["deleteProfileName"] = "-"
        else:
            valuesDict["learnStatus"] = f"Profile '{profile_name}' not found."
        return valuesDict

    def power_device_selected(self, valuesDict, typeId, devId):
        return valuesDict

    def door_device_selected(self, valuesDict, typeId, devId):
        return valuesDict

    def get_power_states(self, filter="", valuesDict=None, typeId="", targetId=0):
        result       = [("-", "-- Select a state --")]
        dev_id_str   = valuesDict.get("powerDeviceId", "") if valuesDict else ""
        if not dev_id_str:
            return result
        try:
            power_dev = indigo.devices[int(dev_id_str)]
            for key, val in power_dev.states.items():
                try:
                    float(val)
                    result.append((key, f"{key}  ({val})"))
                except (TypeError, ValueError):
                    pass
        except Exception as e:
            self.logger.error(f"  Error building power state list: {e}")
        return result

    def get_door_states(self, filter="", valuesDict=None, typeId="", targetId=0):
        result     = [("-", "-- Select a state --")]
        dev_id_str = valuesDict.get("doorSensorDeviceId", "") if valuesDict else ""
        if not dev_id_str:
            return result
        try:
            door_dev = indigo.devices[int(dev_id_str)]
            for key, val in door_dev.states.items():
                result.append((key, f"{key}  ({val})"))
        except Exception as e:
            self.logger.error(f"  Error building door state list: {e}")
        return result

    def validateDeviceConfigUi(self, valuesDict, typeId, devId):
        errors = indigo.Dict()

        if not valuesDict.get("powerDeviceId"):
            errors["powerDeviceId"] = "Please select a power monitoring device."

        power_state_key = valuesDict.get("powerStateKey", "")
        if not power_state_key or power_state_key == "-":
            errors["powerStateKey"] = "Please select the power state key."

        if valuesDict.get("doorSensorEnabled"):
            if not valuesDict.get("doorSensorDeviceId"):
                errors["doorSensorDeviceId"] = "Please select a door sensor device."
            door_state_key = valuesDict.get("doorSensorStateKey", "")
            if not door_state_key or door_state_key == "-":
                errors["doorSensorStateKey"] = "Please select the door state key."

        for field in ("startThreshold", "stopThreshold", "startDebounceTime",
                      "stopDebounceTime", "minimumRunTime", "pollInterval"):
            val = valuesDict.get(field, "")
            try:
                if float(val) < 0:
                    errors[field] = "Must be a positive number."
            except (TypeError, ValueError):
                errors[field] = "Must be a number."

        if valuesDict.get("enableHighLowStates"):
            try:
                float(valuesDict.get("highPowerThreshold", "0"))
            except (TypeError, ValueError):
                errors["highPowerThreshold"] = "Must be a number."

        if valuesDict.get("enableStuckDetection"):
            try:
                if float(valuesDict.get("stuckMaxRunTime", "0")) <= 0:
                    errors["stuckMaxRunTime"] = "Must be greater than zero."
            except (TypeError, ValueError):
                errors["stuckMaxRunTime"] = "Must be a number."

        if len(errors) > 0:
            return (False, valuesDict, errors)
        return (True, valuesDict)

    # ------------------------------------------------------------------ #
    # ACTIONS                                                              #
    # ------------------------------------------------------------------ #

    def _get_action_device(self, plugin_action):
        dev_id = plugin_action.props.get("applianceDeviceId", "")
        if not dev_id:
            self.logger.error("Action: no device specified")
            return None, None
        try:
            device = indigo.devices[int(dev_id)]
        except Exception as e:
            self.logger.error(f"Action: device not found — {e}")
            return None, None
        tracking = self.device_tracking.get(device.id)
        if tracking is None:
            self.logger.warning(f"Action: device {device.name} is not being tracked")
            return None, None
        return device, tracking

    def set_state_idle(self, plugin_action):
        device, tracking = self._get_action_device(plugin_action)
        if device is None:
            return
        self.logger.info(f"Action: manually setting {device.name} to idle")
        self._transition_to_idle(device, tracking)

    def set_state_running(self, plugin_action):
        device, tracking = self._get_action_device(plugin_action)
        if device is None:
            return
        self.logger.info(f"Action: manually setting {device.name} to running")
        self._transition_to_running(device, tracking, datetime.now())

    def set_state_finished(self, plugin_action):
        device, tracking = self._get_action_device(plugin_action)
        if device is None:
            return
        self.logger.info(f"Action: manually setting {device.name} to finished")
        self._transition_to_finished(device, tracking, datetime.now(), device.pluginProps)

    def set_state_unloaded(self, plugin_action):
        device, tracking = self._get_action_device(plugin_action)
        if device is None:
            return
        self.logger.info(f"Action: manually setting {device.name} to unloaded")
        tracking["state"]                = STATE_UNLOADED
        tracking["unload_reminder_sent"] = True
        self._set_device_state(device, STATE_UNLOADED, tracking.get("last_power", 0.0))
        self._fire_trigger("doorOpened", device.id)

    def set_state_stuck(self, plugin_action):
        device, tracking = self._get_action_device(plugin_action)
        if device is None:
            return
        self.logger.info(f"Action: manually setting {device.name} to stuck")
        tracking["state"]            = STATE_STUCK
        tracking["stuck_alert_sent"] = True
        self._set_device_state(device, STATE_STUCK, tracking.get("last_power", 0.0))
        self._fire_trigger("stuckDetected", device.id)

    def reset_cycle_stats(self, plugin_action):
        device, tracking = self._get_action_device(plugin_action)
        if device is None:
            return
        self.logger.info(f"Action: resetting cycle stats for {device.name}")
        tracking["energy_accumulator"] = 0.0
        tracking["peak_power"]         = 0.0
        device.updateStatesOnServer([
            {"key": "cycleDuration",     "value": 0.0},
            {"key": "cycleEnergyUsed",   "value": 0.0},
            {"key": "peakPower",         "value": 0.0},
            {"key": "lastCycleDate",     "value": ""},
            {"key": "lastCycleDuration", "value": 0.0},
            {"key": "lastCycleEnergy",   "value": 0.0},
            {"key": "lastCyclePeak",     "value": 0.0},
        ])

    def reset_cycle_count(self, plugin_action):
        device, tracking = self._get_action_device(plugin_action)
        if device is None:
            return
        self.logger.info(f"Action: resetting cycle count for {device.name}")
        device.updateStateOnServer("cycleCount", 0)
