from pipelines import VOLUME

DEFAULT_VOLUME = 100


def clean_volume(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
        raise ValueError("volume must be an integer from 0 to 100")
    return value


def clean_mute(value):
    if not isinstance(value, bool):
        raise ValueError("mute must be true or false")
    return value


def apply_level(pipe, volume, mute):
    element = pipe.get_by_name(VOLUME)
    element.set_property("volume", volume / 100)
    element.set_property("mute", mute)
