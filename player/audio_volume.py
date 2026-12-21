DEFAULT_VOLUME = 100


def clean_volume(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
        raise ValueError("volume must be an integer from 0 to 100")
    return value
