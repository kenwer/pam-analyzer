"""AppSettings keys that no panel test already covers."""


from pam_analyzer.ui.settings import AppSettings


def test_log_level_defaults_to_warning():
    assert AppSettings().log_level == "WARNING"


def test_a_stored_name_that_is_not_a_level_falls_back_to_warning():
    """A hand-edited or stale INI must not stop the app from starting."""
    AppSettings().log_level = "BANANA"
    assert AppSettings().log_level == "WARNING"


def test_update_check_at_startup_defaults_to_on():
    assert AppSettings().check_updates_at_startup is True


def test_audio_output_defaults_to_the_system_default():
    assert AppSettings().audio_output == (b"", "")


def test_audio_output_round_trips_a_windows_endpoint_id():
    device_id = b"{0.0.0.00000000}.{6f1e2a3b-4c5d-4e6f-8a9b-0c1d2e3f4a5b}"
    AppSettings().audio_output = (device_id, "Kopfhörer (USB Audio)")
    assert AppSettings().audio_output == (device_id, "Kopfhörer (USB Audio)")


def test_playback_volume_defaults_to_full_and_unmuted():
    assert AppSettings().playback_volume == (1.0, False)


def test_playback_volume_round_trips():
    AppSettings().playback_volume = (0.35, True)
    assert AppSettings().playback_volume == (0.35, True)
