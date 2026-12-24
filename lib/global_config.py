import os
import yaml

# It would be nice to put FrozenDict  and freeze_dict in the lib.utils
# but since GlobalConfig is imported in so many places this will lead to circular imports
# This we keep the classes in here as GlobalConfig should have no extra imports
class FrozenDict(dict):
    def __setattr__(self, key, value):
        raise TypeError("GlobalConfig is immutable once loaded! (__setattr__)")

    def __setitem__(self, key, value):
        raise TypeError("GlobalConfig is immutable once loaded! (__setitem__)")

    def __delitem__(self, key):
        raise TypeError("GlobalConfig is immutable once loaded! (__delitem__)")

    def update(self, *args, **kwargs):
        raise TypeError("GlobalConfig is immutable once loaded! (update)")

    def setdefault(self, *args, **kwargs):
        raise TypeError("GlobalConfig is immutable once loaded! (setdefault)")

    # pickle (and copy.deepcopy) rebuild a dict subclass by creating an empty instance and calling __setitem__,
    # which raises here. Rebuild through the constructor instead, which fills the dict without __setitem__.
    # Needed e.g. when parts of the config are passed to a child process via lib/process_isolation.py
    def __reduce__(self):
        return (FrozenDict, (dict(self), ))

# Function to recursively freeze nested dictionaries
def freeze_dict(d):
    if isinstance(d, dict):
        # Convert nested dicts to FrozenDict
        return FrozenDict({k: freeze_dict(v) for k, v in d.items()})
    if isinstance(d, list):
        # Convert lists to tuples (to make them immutable)
        return tuple(freeze_dict(item) for item in d)
    if not hasattr(d, '__class__') and isinstance(d, object): # hasattr __class__ separates actual defined classes from builtins like str
        raise RuntimeError(f"GlobalConfig received object of type {type(d)} in its config initalization. This is not expected and leads to issues as it cannot be made immutable!")

    # Return the object itself if not a dict or list
    return d

# A failed load leaves the GlobalConfig singleton without a .config attribute, so every later GlobalConfig() call
# retries the load and fails again - including the one in error_helpers.log_error. Callers that print errors
# therefore cannot rely on the config. We raise a clear RuntimeError that names the file instead of a bare YAMLError.
def _load_config(config_location):
    with open(config_location, encoding='utf8') as config_file:
        try:
            config = yaml.load(config_file, yaml.FullLoader)
        except yaml.YAMLError as exc:
            raise RuntimeError(f"Config file {config_location} is not valid YAML: {exc}") from exc

    if not isinstance(config, dict):
        raise RuntimeError(f"Config file {config_location} must contain a YAML mapping at the top level, but contained: {type(config).__name__}")

    return freeze_dict(config)

class GlobalConfig:

    # for unknown reasons pylint needs this argument set, although we don't use it. Only in __init__
    # pylint: disable=unused-argument
    def __new__(cls, config_location=f"{os.path.dirname(os.path.realpath(__file__))}/../config.yml"):
        if not hasattr(cls, 'instance'):
            cls.instance = super(GlobalConfig, cls).__new__(cls)
        return cls.instance

    def __init__(self, config_location=f"{os.path.dirname(os.path.realpath(__file__))}/../config.yml"):
        if not hasattr(self, 'config'):
            self.config = _load_config(config_location)
            self.config_location = config_location

    ## add an override function that will always set the config to a new value
    def override_config(self, config_location=f"{os.path.dirname(os.path.realpath(__file__))}/../config.yml"):
        self.config = _load_config(config_location)
        self.config_location = config_location

if __name__ == '__main__':
    print(GlobalConfig().config['measurement'])
