# ApplianceMonitor — Change Log

## 1.1.2
- New device option **Log power history** (off by default). When off, the states that change on every poll (`currentPower`, `cycleDuration`, `cycleEnergyUsed`, `peakPower`, `matchConfidence`) are excluded from Indigo's SQL Logger history via the device's `sqlLoggerIgnoreStates`, keeping the history database small. Appliance state, profiles, door state and last-cycle results are always recorded. Applied when the device starts, so existing devices pick it up after upgrading.

## 1.1.1
- Fixed: a device without a door sensor stayed `finished` forever after its first cycle and never detected another one. The next cycle is now detected straight from `finished`.
- Fixed: a device left `unloaded` (door left open to air) never detected the next cycle. It's now detected from `unloaded`.
- Fixed: restarting the plugin mid-cycle left the cycle stuck in `running` (elapsed time stayed at zero, so it could never finish or be flagged as stuck). The cycle now resumes from its original start time; `finishing` and `finished` are restored too, without re-firing the unload reminder or long-running alert.
- Fixed: saving the device config after pressing Start Learning restarted the device and silently ended the learning session. Auto-Learn fields no longer restart the device, and an active session survives a device restart.
- Fixed: Stuck / Fault Detection ignored your Maximum Run Time once profiles were learned. Your setting now always applies; learned profiles can only lengthen it.
- Profiles now live in `Preferences/Plugins/com.durosity.indigoplugin.appliancemonitor/` (matching the plugin ID). Files in the old `com.durosity.appliancemonitor` folders are moved automatically.
- Learned profiles are cached in memory instead of being re-read from disk on every poll.
- Info.plist links to this repository; the startup log shows the real plugin version.
- Bundle renamed to `ApplianceMonitor.indigoPlugin` (plugin ID unchanged, so existing devices are kept).

## 1.1.0
- Auto-learn profiles with live profile matching (`activeProfile`, `matchConfidence`, `lastCycleProfile`) and the Profile Match Changed / New Profile Learned triggers.
- Permissive threshold envelope built from learned profiles.
- Restarts during learning reset the device to idle cleanly.
- Fixed "UI dynamic list function returned illegal ID string".

## 1.0.0
- Initial version: preset thresholds, debounced start/stop detection, door sensor unload tracking, long-running, stuck and unload-reminder alerts, high/low power sub-state and cycle statistics.
