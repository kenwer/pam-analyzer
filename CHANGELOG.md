# Changelog

## Unreleased
### Changed
- [Dev] Upgrade dependencies.

## [0.13.0] - 2026-12-15
### Added
- The spectrogram of a detection's recording:
  - has time and frequency axes
  - can be zoomed and panned in time:
    - using the wheel (Cmd/Ctrl+scroll) or a trackpad pinch
    - with buttons to show the whole file or the detection
  - responds to keys:
    - J scrolls back to the detection start, and B to the file start
    - W shows the whole file, and Z the detection
    - + and - zoom in and out
  - marks every detection in a lane under it, stronger the higher its confidence
  - moves its playback marker more smoothly
  - opens faster on the detection with just a few seconds around it
- A campaign's species list is edited in a searchable tree of every model's species.
- A species list can start from the species expected at a location.
### Changed
- The BirdNET tab is now called Models, and the Examine tab is now called Detections.
- The spectrogram has more contrast, and its colors mean the same level in every recording.
- New projects use BirdNET v3.0 by default.
- Analysis no longer limits a window to its 50 highest-scoring species.
- Location mode for BirdNET v3.0 and Perch uses the BirdNET geo model 4.0.
- Species names follow BirdNET+ Taxonomy v0.6.
- Perch and BirdNET v2.4 sounds that BirdNET+ Taxonomy lists, such as Acoustic guitar, use its names.
- [Dev] To save RAM, analysis collects results one file at a time.
- [Dev] Upgrade dependencies.
- [Dev] birdnet's log records go to the app log.
- [Dev] The birdnet lib downloads nothing on its own.
### Fixed
- A campaign with .m4a or .wma files no longer fails its analysis.
- A failed analysis says what went wrong instead of calling itself cancelled.
- An analysis that skips unreadable recordings says so when it finishes.
- Detections saved again from Excel or LibreOffice load again.
- A species list holding only comments no longer removes every detection.
- A species list saved in the Windows ANSI code page no longer stops its campaign from opening or running.
- A project folder whose name begins like the home folder is no longer shown as a garbled `~` path.
- Location mode for BirdNET v2.4 no longer removes its detections of dogs, people, engines and other non-animal sounds.
- Space plays the detection again right after choosing a campaign or changing Best detections.

## [0.12.1] - 2026-12-08
### Added
- The Examine table shows each confidence score as a bar, so strong detections stand out at a glance.
### Changed
- Confidence score values in the Examine table use equal-width digits, so they line up down the column and are easier to compare.
- [Dev] Upgrade dependencies.
### Fixed
- On macOS, table grid lines and header dividers follow a switch between light and dark mode.

## [0.12.0] - 2026-12-07
### Added
- Detections can be marked for a recheck with the new Verified value `recheck` (shortcut R).
- The Examine panel remembers how you left each project and restores it when you reopen the project:
  - the selected campaign
  - the Best detections settings
  - the sort order and column filters
  - the hidden columns
- Improved audio player on the Examine panel with:
  - buttons to jump to the start of the detection or the beginning of the audio recording
  - added audio output control menu with:
    - a Slider do adjust the volume and/or mute
    - a list of audio output device to choose from
- Double-clicking a result on the BirdNET panel opens its campaign on the Examine panel.
- Right-clicking a result on the BirdNET panel opens its CSV or campaign folder.
- A detections CSV can be moved to the trash from the BirdNET panel.
### Changed
- The BirdNET panel lists each campaign once, with a detections column per model.
- A seek in the audio player keeps playing past the end of the detection.
- Analyses run faster with all three models.
- The update dialog lists the changes of every release since the installed version.
- The macOS DMG window shows where to drag the app to install it.
- Columns of the Examine table can no longer be reordered by dragging.
- Extra species languages are removed from the project settings and the Examine table.
  - New detection CSVs always have the same columns in the same order.
- Deleting a campaign moves it to the trash.
- Notifications:
  - Error and warning notifications stay until dismissed, all others close automatically
  - A failed analysis is reported in a notification and on the BirdNET panel instead of a dialog
- A disabled Run button on the BirdNET panel says why in its tooltip.
- [Dev] Rework the application architecture:
  - Project settings and detection edits save through one debounced saver
  - Background work runs on a shared TaskRunner, with Notifier and Services wired into quit and project switches
  - A session Project loads and leaves projects and replaces AppState
  - Analyses, imports, model installs and app updates each run through their own orchestrator
  - The audio and analysis inventories live in an InventoryStore
  - The campaign list and combos bind to a shared CampaignModel
  - Every detection edit goes through ReviewSession
  - The Examine table's sort, filters and hidden columns live in FilterTableView
  - A test checks that each package imports only the layers below it
- [Dev] pyright type-checks `src` and `tests` in standard mode.
- [Dev] `poe lint` also runs ty through `uv check`.
- [Dev] Upgrade dependencies.
### Removed
- Legacy `.pamproj` project files can no longer be migrated.
### Fixed
- The columns menu no longer toggles the wrong column when an analysis adds a column while it is open.
- Opening a project without campaigns no longer shows the previous project's detections.
- Updates on macOS no longer fail when the downloaded disk image is briefly busy.
- The status bar keeps showing a running task after a short message.
- Opening a project on a network drive no longer freezes the app while the detections load.

## [0.11.3] - 2026-11-24
### Fixed
- The location filter on the Campaigns panel no longer shows the map twice.

## [0.11.2] - 2026-11-24
### Changed
- Faster app startup due to lazy loading of the spectrogram and the map code.
- [Dev] Upgrade dependencies.

## [0.11.1] - 2026-11-21
### Added
- [Dev] The log records how long each startup phase takes.
- [Dev] Upgrade dependencies.
### Changed
- Analyses with a species filter finish faster.
- The analysis progress shows more details about what each step is doing.

## [0.11.0] - 2026-11-20
### Added
- Initial support for the final BirdNET v3.0 model release.
### Changed
- BirdNET v3.0 replaces the BirdNET v3.0 preview 3.1 model:
  - The v3.0 model is downloaded on its first run or from the BirdNET panel. The preview's model files are then deleted.
  - New detections are saved to `detections-BirdNET-3.0.csv`. Detections from the preview still load.
  - A project whose model selection was the preview now selects 3.0.
  - More species have a Chinese common name
  - When species are filtered by recording location, non-animal sounds such as engines and sirens are no longer filtered out.
- Running a model again on a campaign with reviewed detections asks before replacing them.
- Species names of every model follow [BirdNET+ Taxonomy](https://birdnet.cornell.edu/taxonomy/) v0.5 ([CSV/JSON download](https://birdnet.cornell.edu/taxonomy/api/download/zip)):
  - A species has the same name no matter which model detected it.
  - BirdNET v3.0 already uses this taxonomy. Detections from BirdNET v2.4 and Perch 2.0 are translated to it:
    - Species with an outdated scientific name get the current one, e.g. `Emberiza schoeniclus` becomes `Schoeniclus schoeniclus`.
    - Species the taxonomy lumps together are reported as one, e.g. BirdNET v2.4's separate redpoll species are all reported as `Acanthis flammea`.
    - Common names in all languages are taken from the taxonomy for species BirdNET v3.0 also detects.
    - Species the taxonomy splits, or does not list, keep the name the model gives them.
- Exported audio snippet names include the model, and snippets of one export no longer overwrite each other.
- [Dev] Tests fail instead of downloading a model `poe prewarm` did not cache.
- [Dev] `poe lint` also runs pyright and checks `scripts/`, and a pre-commit hook runs `poe lint`.
- [Dev] `scripts/build_species_aliases.py` regenerates the species alias table from the pinned taxonomy release.
- [Dev] BirdNET module names state which model version they belong to.
- [Dev] Upgrade dependencies.
### Fixed
- The Examine panel's filter inputs no longer show filters that stopped applying after switching campaigns or finishing an analysis.
- A review edit in the Examine panel is saved even when switching campaigns, closing the project or quitting within half a second of it.
- Downloading a newer version of a model no longer leaves the old version's checksum file in the models folder.
- [Dev] `scripts/run_analysis.py --campaign` finds campaigns with non-ASCII names on macOS.
- [Dev] `scripts/run_analysis.py` exits with a non-zero code when a run is cancelled or fails.

## [0.10.2] - 2026-11-18
### Fixed
- Issue v0.10.1 introduced that opening, creating or dropping a project failed.

## [0.10.1] - 2026-11-16
### Changed
- Shortcuts:
  - Ctrl+/ or F1 (⌘/ or ⌘? on macOS) opens the keyboard shortcuts list.
  - On the Campaigns panel, Backspace removes a recent project or deletes a campaign, just like Delete.
  - Alt+F4 quits on Windows, where the Quit action is now named Exit.
  - The keyboard shortcuts list shows only the keys for the platform the app runs on.
  - The keyboard shortcuts moved from `SHORTCUTS.md` into the README.
- Clicking the "Campaigns" header on the Campaigns panel shows the overview of all campaigns.
- Links in the app are no longer underlined.
- The logging entries moved to a new Help > Debug submenu, which also opens the models and install folders.
- Downloading a model and updating the app use buttons, and links only open web pages or folders.
- [Dev] Remove unused internal code.
- [Dev] Cleanup the test suite and drop low-signal tests.
- [Dev] `scripts/build.py` no longer has a `--stage` option.
- [Dev] Upgrade dependencies, including onnxruntime 1.32.0.
### Fixed
- Opening a project shows the Campaigns panel overview instead of a campaign's details.
- The Analyze panel no longer overcounts detections whose comment spans several lines.

## [0.10.0] - 2026-11-11
### Added
- Help menu option to toggle the update check at startup.
### Changed
- Models are no longer bundled. Each engine downloads its files on its first run or on user request.
- The BirdNET panel shows the selected model's info and download status.
- BirdNET v2.4 is downloaded as upstream's Keras weights from Zenodo and converted to ONNX on first run.
- Downloaded models are kept in the app's user data folder, so updates keep them. The Windows uninstaller removes them.
- [Dev] `poe prewarm` downloads the models through the app's model store.
- [Dev] The Build workflow no longer restores the models cache or runs the tests.
- [Dev] `scripts/build.py --stage app|installer` builds the Windows app and installer separately.

## [0.9.2] - 2026-11-09
### Changed
- Updates verify certificates with the OS trust store.
- [Dev] Update Python to 3.14.10.
- [Dev] Simplify `pyproject.toml` and add a `compile-qt` poe task that runs `compile-ui` and `compile-qrc`.
- [Dev] Add `upgrade-python` and `upgrade-deps` poe tasks, and move pytest config to [tool.pytest].

## [0.9.1] - 2026-11-08
### Changed
- The Linux ARM release is named `PAM-Analyzer-linux-aarch64.AppImage` instead of `PAM-Analyzer-linux-arm64.AppImage`.

## [0.9.0] - 2026-11-08
### Added
- The app checks for new versions and allows to install them from inside the app.
### Changed
- Releases ship as installers: a DMG on macOS, a setup.exe on Windows, an AppImage on Linux.
- Windows and Linux builds no longer unpack on launch. The old unpack caches are removed on first start.
- [Dev] version is set via `uv version` instead of hatch-vcs.

## [0.8.0] - 2026-11-06
### Added
- A "Best detections" box in the Examine panel shows the top N by confidence per species, in all ARUs or each ARU, for all time, each week or each day, and from each model when there are several.
- Info line above the Examine table shows the detection count after each filtering step: Campaign -> Column Filters -> Best Detections.
- Column filters can be cleared using ⓧ on hover and also with Esc while typing.
### Changed
- Improved Recording_Time handling:
  - The time is read from the recorder's metadata (GUANO) first, then from the filename
  - Imported recordings keep their time even if the file is renamed later
  - The import warns when a recording's metadata and filename disagree
- [Dev] Upgrade dependencies, including birdnet to 1.4.
### Fixed
- Prefixed recordings without GUANO are no longer sorted into a week by file time.
- Empty recordings no longer fail the import. They are left out and reported.

## [0.7.7] - 2026-11-03
### Fixed
- Recording_Time is no longer blank for files whose recorder serial ends in digits, like `248D9B0164876836_20260520_075600.flac`.
- [Dev] `scripts/backfill_recording_time.py` fills the blank times in existing detection CSVs.

## [0.7.6] - 2026-10-22
### Changed
- Disable onnxruntime telemetry.
- [Dev] Upgrade dependencies, including onnxruntime 1.31.0.
- [Dev] Dev builds take their version and archive name from git, like `0.7.6.dev2`.

## [0.7.5] - 2026-10-20
### Changed
- Quitting asks before stopping a running analysis or import, then hides the window while background tasks stop.
- Quitting no longer waits for a project to finish opening or for file sizes to be read.
- [Dev] A release no longer invalidates the CI models cache.
- [Dev] The release script skips the pre-push hook.
- [Dev] Qt warnings no longer clutter the test output.
### Fixed
- A rare crash when the audio player is deleted while a background thread is running.
- Quitting after an analysis no longer warns about leaked semaphores.
- A folder import no longer stays busy when its last card cannot be read.
- A rare error when a delayed UI update runs after its panel or editor is closed.

## [0.7.4] - 2026-10-09
### Changed
- [Dev] Upgrade dependencies, including Polars 2.0 and PySide 6.12.
- [Dev] The build no longer bundles pandas and pyarrow.
- [Dev] Pin Python to 3.14.8 and only use uv-managed interpreters.
- [Dev] CI prewarms the models once for all platforms.
### Fixed
- Windows: the campaign map no longer crashes the app when another OpenSSL is on the PATH.

## [0.7.3] - 2026-10-02
### Added
- Context menu on the Examine table to:
  - copy the clicked cell, the selected rows (with or without headers) or the audio file path
  - filter by the clicked value or clear all filters
  - mark the selected rows as true, false, uncertain or unset
  - open the folder of the audio file
  - export the selected rows as audio snippets
- `Ctrl+C` / `⌘C` copies the selected rows of the Examine table.
### Changed
- On the Examine data table the `T`, `F` and `U` shortcuts adjust `Verified` on all selected rows.
- Improved performance when selecting and marking many rows in large Examine tables.
- [Dev] UI tests wait for the window to be exposed and share one QSettings isolation fixture.
- [Dev] Tests no longer capture Qt log messages, which fixes a rare segfault in the macOS test run.
- [Dev] Upgrade dependencies.

## [0.7.2] - 2026-10-01
### Changed
- Improved file naming when exporting audio snippets.
- The CSV and audio snippet export dialogs remember the folder of the last export.
- Selecting the checked `Blank` or `Not blank` column filter again in the Examine panel removes the filter.
### Fixed
- A column filter set to `Blank` or `Not blank` in the Examine panel can be changed again.
- Playing a detection from a newly loaded audio file no longer occasionally starts at the beginning of the file.

## [0.7.1] - 2026-09-29
### Added
- New help menu entry `Keyboard Shortcuts` that shows the list of shortcuts.
- Open a project by drag&drop its folder onto the welcome screen.
- Show toast messages when:
  - a CSV or audio snippet export finishes or fails (plus a "Show in file manager" link)
  - an analysis finishes (plus a "Show results" link)
  - an SD card or folder import finishes or fails
  - errors and notices occur that previously opened a modal dialog
- Exporting audio snippets shows a cancellable progress dialog.
- Recent projects on the welcome screen can be removed from the list or pointed to a new folder via `Locate…`.
### Changed
- Audio snippets are exported as FLAC instead of WAV.
- Values of editable cells in the Examine panel can be changed using a single click.
- New campaign shortcut is now Shift+Ctrl+N, so Ctrl+N always creates a new project.
- The export menu entries are disabled while the table shows no rows.
- [Dev] Switch to the Polars CSV writer to speed up CSV updates.
- [Dev] Use Polars frame (DetectionStore) instead of a list of Detection objects.
- [Dev] Upgrade dependencies.
- [Dev] BirdNET v2.4 ONNX conversion downloads the shared SavedModel zip only once.
### Fixed
- Editing a detection in the Examine panel (e.g. adjusting the Comment) only writes the CSV the detection belongs to.

## [0.7.0] - 2026-08-31
### Added
- Add BirdNET-3.0-preview3.1 model with the following adjustments:
  - The preview names 27 species twice, under an old and the current genus. Both classes now resolve to the current name, so a segment yields one row instead of two, at the higher confidence.
  - Location mode now also accepts in-region detections that the preview reports under the old genus.
  - A language column now shows the translated common name for those 27 birds, where the duplicate class had only an English name or none.
  - The German name for `Tyto alba` is corrected from `Amerikaschleiereule`, which belongs to `Tyto furcata`.
  - A window with no signal at all (a dead channel, a dropout) makes the preview score every class as NaN. Those detections are dropped and logged instead of aborting the campaign.
- `Help -> Log Level` allows to change how much detail will be in the log.
### Fixed
- Species lists no longer truncate names that contain an underscore, so Perch's sound-event classes such as `Acoustic_guitar` work as list or must-have entries.
- On Windows, the selected tab in the main window is now visibly highlighted.
- Fix the Windows exe exiting when launched from a terminal.
- [Dev] On Windows, log lines that Qt writes to the console are no longer garbled into CJK characters when the .exe is launched from a terminal.
- UI should now also work in dark mode.
- [Dev] SpectrogramWidget stops its render thread when the widget is destroyed, not only when the application quits.
### Removed
- The project Species taxonomy setting. Detections are always written under BirdNET-3.0 scientific names.
### Changed
- [Dev] The distributables are built with Nuitka.
- Perch-2.0 and BirdNET v2.4 now run on ONNX Runtime.
- The top_k is now set to 50 for all model runners to lower RAM usage. Results for a large campaign now take about 100 MB of RAM during a run instead of 22 GB.
- The Main and Extra species language settings both offer the 18 languages every shipped model can produce. A project naming any other language opens on `en_us`, and its unsupported Extra languages are dropped.
- [Dev] Model labels are mapped to the BirdNET-3.0 set of scientific names as they leave the model, rather than rewritten on the way to the CSV.
- [Dev] The build converts BirdNET v2.4 from upstream's SavedModel to ONNX, because no upstream ONNX export exists.
- [Dev] `ai-edge-litert` is no longer installed or bundled. A `[tool.uv]` override drops it along with `ml-dtypes` and `backports-strenum`.
- Species lists accept a name written under either BirdNET v2.4's or v3.0's spelling. `Accipiter gentilis` and `Astur gentilis` both match whichever engine runs.
- [Dev] The build fails if the model tree does not reach the finished bundle, instead of shipping a binary that re-downloads on first use.
- [Dev] `BaseAnalysisRunner` subclasses now bind a `TaxonomyServices`, so the shared pipeline no longer hardcodes one model version's species axis, geo filter and locale set.
- [Dev] Replace `taxonomy_crosswalk` with the `species_names` module. Its `canonical` function maps any model label to the one name this app knows it by.
- [Dev] Drop the `[tool.uv]` environment pins that existed to route around TensorFlow wheels.
- [Dev] The CI model cache key includes `scripts/build.py`, `scripts/convert_birdnet_2_4_onnx.py` and `scripts/fetch_perch_onnx.py`, so changing the bundled model set, how v2.4 is converted, or the pinned Perch export invalidates it.
- [Dev] Upgrade dependencies and upgrade Python to 3.14.

## [0.6.0] - 2026-08-04
### Added
- New project setting that allows to choose the taxonomy for species names.
- [Dev] `taxonomy_crosswalk` module and `scripts/build_taxonomy_crosswalk.py` for the bundled BirdNET/Perch rename table.
### Fixed
- The status bar now names the model that is actually running instead of always saying BirdNET.
- Space and the other single-key shortcuts now work right after switching to the Examine panel (without selecting a row first).
### Changed
- Species lists accept either the BirdNET or Perch spelling of renamed birds (e.g. `Accipiter gentilis` / `Astur gentilis`), and a project Species taxonomy setting normalizes model output to one scientific-name axis.
- [Dev] CI runs the test suite on every commit but only builds distributables on manual dispatch or release.
- [Dev] Bump GitHub Actions `checkout`, `cache`, `upload-artifact`, `action-gh-release`, `setup-uv`.
- [Dev] Extract the shared CI setup, test, and build steps into local composite actions `setup-env`, `run-tests`, `build-dist`.
- [Dev] Upgrade dependencies.

## [0.5.5] - 2026-07-30
### Changed
- Projects open faster, and importing audio or managing campaigns no longer freezes the UI while the audio inventory updates in the background.
- [Dev] Add `AudioInventoryRefresher` that resolves or rebuilds sizes for the audio inventory off the UI thread.
- [Dev] Split the per-campaign result element into `CampaignRunResult` and `AnalysisInventoryEntry`.

## [0.5.4] - 2026-07-28
### Fixed
- Cancelling or failing an analysis run now shows the campaigns that already finished, instead of a blank results panel.
### Changed
- [Dev] Split the analysis run result from the on-disk results inventory into separate domain types (`AnalysisRunResult`/`RunStatus`, `AnalysisInventory`).

## [0.5.3] - 2026-07-28
### Added
- The BirdNET results summary now breaks the detection and CSV counts down per-model.
- The Examine panel also shows detection counts per-model.
### Changed
- The BirdNET progress now labels the ETA as campaign-specific.
- The analysis log now splits species-filter drops into out-of-region and off-axis (taxonomy mismatch or non-bird) counts.
- Document the BirdNET and Perch taxonomy differences and their effect on Perch output in the README.
- [Dev] Refactor the codebase to use a richer domain model.
  - Campaign, Project, and detections now persist themselves and the repo classes were removed.
  - Split the domain `entities.py` into per-concept modules.
  - Refactor the filter operators into per-operator classes.
  - Give the species filter its own domain module (`SpeciesFilter`) that owns sidecar persistence and allow-list resolution.
- [Dev] Upgrade dependencies.
### Fixed
- Changing Max per ARU/Species no longer clears the active column filters. The cap now applies after the filters.
- Each campaign's CSV now appears complete or not at all. Killing the app no longer leaves a half-written detections CSV.
- Deleting a campaign and creating (or renaming to) the same name no longer shows the old campaign's imported file count.
- Renaming a campaign now updates its imported file count instead of leaving it stranded under the old name.

## [0.5.2] - 2026-07-23
### Added
- The Campaigns panel overview now shows a project-wide summary (total campaigns, ARUs, recordings, disk usage, and date range).
### Changed
- Min confidence, Overlap, and Languages moved from the BirdNET panel to project-wide settings in the Project panel.
- Overlap is now capped at 2.5 s for every model.
- Opening a project now loads on a background thread and shows an "Opening..." indicator.
- The window title now shows the app version.
- Show project folder link in the Project panel instead of the BirdNET panel.
### Fixed
- The campaign creation form no longer stays open after a successful save, which made the next save report that the campaign already exists.
- Campaign names Windows cannot store (trailing dot, reserved device names like `CON`) are now rejected.

## [0.5.1] - 2026-07-19
### Added
- Better date and time filters for the examine panel.
- New "Is one of" filter for Campaign, ARU, Species, Model, Verified, and Corrected_Species.
- Pressing Enter in a filter input applies the filter immediately and moves focus to the table.
### Fixed
- Typing in a filter input no longer loses focus when the selected row is filtered out.

## [0.5.0] - 2026-07-17
### Added
- File > Open Legacy Project File... migrates a legacy `.pamproj`.
### Changed
- Projects are now self-contained folders. The `pam-analyzer.toml` file inside the project folder stores the settings. The audio root and detections output path settings are gone. New Project and Open Project pick a folder instead of a file.
- Detection CSVs now live inside each campaign folder as `detections-{model}.csv`, with File paths relative to the campaign folder.
- Location-mode species lists are written as `applied-species-list.txt` inside the campaign folder.
- Project settings save automatically on every change. The Save and Save As menu items have been removed.
- Opening a legacy `.pamproj` project offers a migration that moves the detection CSVs into their campaign folders and keeps the old file as `.bak`.
### Fixed
- SD card import no longer aborts when the card contains an inaccessible OS-generated directory, such as macOS's `.Spotlight-V100`.

## [0.4.1] - 2026-07-14
### Fixed
- [Dev] Pin the Perch v2 model to Kaggle version 1, so builds, tests, and the app always use the exact same checkpoint.

## [0.4.0] - 2026-07-14
### Added
- The Campaigns panel now shows an overview of all campaigns and their ARUs when no campaign is selected.
- Add support importing audio from folders via drag&drop at the campaign's detail panel.
- Add context menu entries to the campaign list to allow to
  - create a new campaign
  - sort the campaign list
  - open a campaign folder in the file manager
- [Dev] Add a pre-push git hook that runs the fast test suite, plus `poe install-hooks` to enable it.
### Changed
- Recent folder paths on the welcome screen now show `~` instead of the full home directory path.
- The recent projects list on the welcome screen now grows with the window instead of staying at a fixed size.
- File listing and size checks now run in parallel instead of one at a time. This mainly helps on network shares (e.g. SMB), where each check is a network round trip. Goal is to speed up scanning the audio folder when opening a project and after ARU data imports. 
- Faster WAV imports to network shares (e.g. SMB) as the transcode now runs local and sends only the finished FLAC.
- [Dev] Consolidate the detection schema (columns, CSV serialization, filename pattern) into `domain/detection_schema.py`. All readers and writers derive from it.
- [Dev] Analysis runners now build domain `Detection` objects and serialize them through the detection schema, removing the last hand-built CSV row writer. Freshly written CSVs use the same number formatting as annotation saves (e.g. `0.85` instead of `0.8500`).
- [Dev] Name the week `-1` sentinel `WEEK_YEAR_ROUND` in the domain and use it everywhere it appears (geo filter, CSV Week column, audio inventory). It mirrors the birdnet geo API, where week -1 requests the year-round species list.
- [Dev] Move `AppSettings` from `app/` to `ui/` and enforce the ARCHITECTURE.md layer import rules with a new test case.
- [Dev] Let CI run the full test suite, including the slow Perch tests.
- [Dev] Upgrade dependencies.
- Drop Intel Mac (macOS x86_64) support. Google stopped shipping macOS x86_64 TensorFlow wheels after 2.16, and Perch v2 requires 2.17+.
- [Dev] Upgrade Python from 3.12 to 3.13 (the latest that are supported by birdnet and TensorFlow).
- [Dev] Guard CI against hanging tests and skip the Perch cancellation test.
- [Dev] CI runs the fast tests and the slow model tests as separate pytest invocations.
- [Dev] Perch runner tests analyze a 60s audio like real AudioMoth recordings.
### Fixed
- [Dev] Re-enable the macOS (arm64) CI build.
- Detections CSV discovery no longer misbehaves for campaign names containing glob characters such as `[`, `]`, `*`, or `?`.
- Saving detection edits (Verified, Corrected Species, Comment) now writes the CSV atomically via a temp file. A crash or power loss during save can no longer truncate the file and lose annotations.

## [0.3.1] - 2026-07-09
### Changed
- [Dev] Upgrade dependencies.
### Added
- Add more logging and a "Help > Open Log Folder" menu action that opens the app's log directory directly in the file browser, so Windows users no longer need to navigate to the hidden `%LOCALAPPDATA%` folder manually.

## [0.3.0] - 2026-06-25
### Added
- Add support for importing audio from Wildlife Acoustics Song Meter Micro devices:
  - Song Meter cards are detected alongside AudioMoth cards: recordings live under `Data/` and the card carries a `<serial>_Summary.txt` deployment log at its root.
  - The default SD card volume name pattern now matches both AudioMoth (`MSD-`) and Song Meter (`2MM`) cards.
  - The `<serial>_Summary.txt` log is copied through untouched, the same way AudioMoth's `CONFIG.TXT` is.
### Fixed
- Editing the SD card name regex in project settings no longer loses keyboard focus after each character, so it can be typed in one go.

## [0.2.0] - 2026-06-23
### Added
- Add support for FLAC audio:
  - WAV recordings are transcoded to FLAC on import (lossless, 16-bit PCM) to save disk space.
  - FLAC files already on the SD card are imported unchanged.
  - Analysis, playback, spectrogram, and snippet export all work with FLAC.
  - GUANO metadata (timestamp, location, device) gets re-embedded into the FLAC as a 'GUANO' Vorbis comment.
### Changed
- [Dev] Release script also handles uv.lock.
### Fixed
- Perch analysis no longer contacts Kaggle on each run: bundled builds resolve the model version from the bundled cache, so Perch runs fully offline and an upstream version bump can no longer trigger a re-download.

## [0.1.2] - 2026-06-19
### Changed
- [Dev] Upgrade dependencies.
### Fixed
- Windows: model files are now bundled, so analysis runs offline instead of downloading the models on first run.
- Windows: BirdNET and Perch analysis no longer crashes with "'NoneType' object has no attribute 'write'".

## [0.1.1] - 2026-05-28
### Changed
- Disable macOS release as its size exceeds the GitHub release limit.
- [dev] Switch CI to run test-fast and omit the slow tests.

## [0.1.0] - 2026-05-27
### Added
- Initial release with MVP functionality.
- Project management: create, load, save, and reopen recent projects (`.pamproj` format).
- Campaign management panel to organize monitoring deployments, including location selection via an interactive map picker.
- SD import functionality at campaign level to load audio files from SD cards into local directories.
- Species list support: load custom species list files when creating campaigns.
- Audio analysis via BirdNET-2.4 and Perch-2.0 models with configurable min confidence and overlap.
- Examine panel with data table displaying detections, supporting filters, column visibility toggles, auto-sizing, and data exporting.
- Integrated audio player with spectrogram for quick playback of detected snippets.
