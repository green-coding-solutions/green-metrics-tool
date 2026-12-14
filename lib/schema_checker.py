import os
import string
import re
from schema import Schema, SchemaError, Optional, Or, Use, And, Regex
from datetime import datetime

# https://github.com/compose-spec/compose-spec/blob/master/spec.md

VALID_CHARS = set(string.ascii_letters + string.digits + '_' + '-')

VALID_CHARS_SPACE = VALID_CHARS.copy()
VALID_CHARS_SPACE.add(' ')

def flow_runs_on_host(flow):
    # An omitted value or YAML null (container: null / container:) requests host execution.
    # The literal string 'None' is deliberately not accepted as it is a valid container name.
    return flow.get('container') is None

class SchemaChecker():
    def __init__(self, validate_compose_flag):
        self._validate_compose_flag = validate_compose_flag

    def no_newlines(self, value):
        if re.findall(r'\n', value):
            raise SchemaError(f"{value} must not contain a newline character")
        return value


    def is_valid_string(self, value):
        if not set(value).issubset(VALID_CHARS):
            raise SchemaError(f"{value} does not use valid characters! (a-zA-Z0-9_-)")
        return value

    def is_valid_string_with_spaces(self, value):
        if not set(value).issubset(VALID_CHARS_SPACE):
            raise SchemaError(f"{value} does not use valid characters! (a-zA-Z0-9_-) and space")
        return value

    def regex_has_two_groups(self, value):
        try:
            regex = re.compile(value)
        except re.error as exc:
            raise SchemaError(f"Regex {value} for custom metric did not compile: {exc} ") from exc
        if regex.groups != 2:
            raise SchemaError(f"Regex {value} did not have two capture groups that capture TIMESTAMP_IN_MICRO_OR_NANOSECONDS and NUMERIC_VALUE")
        return value

    def is_non_negative_integer(self, value):
        # Custom metric values are parsed as int64 and stored as bigint, so a default must be one too.
        # bool is a subclass of int in Python and must be rejected explicitly
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2**63 - 1:
            raise SchemaError(f"Default value '{value}' for custom metric must be a non-negative integer that fits into a bigint (0 to {2**63 - 1})")
        return value


    def contains_no_invalid_chars(self, value):
        bad_values = re.findall(r'(\.\.|\$|\'|"|`|!)', value)
        if bad_values:
            raise SchemaError(f"{value} includes disallowed values: {bad_values}")
        return value

    def is_valid_commit_hash(self, value):
        pattern = r'^([a-zA-Z][a-zA-Z0-9_\-\./]*|[0-9a-f]{7,40})$'
        if not bool(re.fullmatch(pattern, value)):
            raise SchemaError(f"Commit Hash '{value}' may only be branch name, tag name or SHA-1 hash")
        return value

    def not_empty(self, value):
        if value.strip() == '':
            raise SchemaError('Value cannot be empty')
        return value

    ## If we ever want smarter validation for ports, here's a list of examples that we need to support:
    # - 3000
    # - 3000-3005
    # - 8000:8000
    # - 9090-9091:8080-8081
    # - 49100:22
    # - 8000-9000:80
    # - 127.0.0.1:8001:8001
    # - 127.0.0.1:5000-5010:5000-5010
    # - 6060:6060/udp

    def validate_compose_include(self, value):
        #!include compose.yml
        # make sure value starts with the string '!include', then space, then a valid yaml file name
        # make sure that compose yaschemaml exists
        if not value.startswith('!include '):
            raise SchemaError(f"{value} does not begin with !include")
        if (not value.endswith('.yml') and not value.endswith('.yaml')):
            raise SchemaError(f"{value} does not end with a valid yaml filename")

        if self._validate_compose_flag is True:
            # Extract the filename from the value
            filename = value[len('!include '):]

            # Make sure that the compose yaml exists
            if not os.path.exists(filename):
                raise SchemaError(f"{filename} does not exist")

        return value

    def validate_networks_no_invalid_chars(self, value):
        if isinstance(value, list):
            for item in value:
                if item is not None:
                    self.contains_no_invalid_chars(item)
        elif isinstance(value, dict):
            for key, item in value.items():
                self.contains_no_invalid_chars(key)
                if item and 'internal' in item:
                    if not isinstance(item['internal'], bool):
                        raise SchemaError("networks modifier 'internal' must be boolean")
        else:
            raise SchemaError("'networks' should be a list or a dictionary")

        return value

    def validate_volumes(self, value):
        # Top-level volumes can be a single volume name or a dict of volume names.
        # Volume names are used to create ephemeral docker volumes and thus must be strict
        if isinstance(value, str):
            self.is_valid_string(value)
        elif isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise SchemaError(f"volume name '{key}' must be a string")
                self.is_valid_string(key)
                if item is None:
                    continue
                if not isinstance(item, dict):
                    raise SchemaError(f"volume '{key}' must either have no value or a dictionary as value")
                if 'external' in item and not isinstance(item['external'], bool):
                    raise SchemaError(f"volumes modifier 'external' of volume '{key}' must be boolean")
        else:
            raise SchemaError("'volumes' should be a string or a dictionary")

        return value

    def check_usage_scenario(self, usage_scenario):
        # Anything with Optional() is not needed, but if it exists must conform to the definition specified
        usage_scenario_schema = Schema({
            'name': str,
            'author': And(str, Use(self.not_empty)),
            'description': And(str, Use(self.not_empty)),
            Optional('ignore-unsupported-compose'): bool,
            Optional('version'): Or(str, int, float, datetime), # is part of compose. we ignore it as it is non functionaly anyway
            Optional('architecture'): And(str, Use(self.not_empty)),
            Optional('custom_metrics'): {
                And(str, Use(self.not_empty), Use(self.is_valid_string)): {
                    'unit': And(str, Use(self.not_empty), Use(self.no_newlines)),
                    Optional('regex'): And(str, Use(self.not_empty), Use(self.regex_has_two_groups)),
                    Optional('sci'): bool,
                    Optional('type'): Or('TOTAL', 'MEAN', 'LAST'),
                    Optional('default'): Use(self.is_non_negative_integer),
                },
            },

            Optional('networks'): Or(
                dict,
                [And(str, Use(self.contains_no_invalid_chars))],
            ),
            Optional('volumes'): Or(
                dict,
                And(str, Use(self.contains_no_invalid_chars))
            ),
            Optional('relations'): {
                And(str, Use(self.not_empty), Use(self.is_valid_string)): {
                    'url': And(str, Use(self.not_empty)),
                    Optional('branch'): And(str, Use(self.not_empty)),
                    Optional('commit_hash'): And(str, Use(self.not_empty), Use(self.is_valid_commit_hash)),
                }
            },
            Optional('services'): {
                Use(self.contains_no_invalid_chars): {
                    Optional('restart'): str, # is part of compose. we ignore it as GMT has own orchestration
                    Optional('expose'): [str, int], # is part of compose. we ignore it as it is non functionaly anyway
                    Optional('init'): bool,
                    Optional('image'): And(str, Use(self.not_empty)),
                    Optional('build'): Or(
                        And(str, Use(self.not_empty)),
                        {
                            Optional('context'): And(str, Use(self.not_empty)),
                            Optional('dockerfile'): And(str, Use(self.not_empty)),
                            Optional('target'): And(str, Use(self.not_empty), Regex(r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')),
                            Optional('args'): Or(
                                {And(str, Use(self.not_empty)): Or(str, int, float, bool, None)},
                                [
                                    Or(
                                        And(str, Use(self.not_empty)),
                                        {And(str, Use(self.not_empty)): Or(str, int, float, bool, None)}
                                    )
                                ]
                            ),
                        }
                    ),
                    Optional('networks'): Or(
                        [And(str, Use(self.contains_no_invalid_chars))],
                        {
                            Use(self.contains_no_invalid_chars):
                                Or(
                                    None,
                                    { 'aliases': [Use(self.contains_no_invalid_chars)] }
                                )
                        }
                    ),
                    Optional('environment'): Or(
                        dict,
                        [And(str, Use(self.not_empty))]
                    ),
                    Optional('labels'): Or(
                        dict,
                        [And(str, Use(self.not_empty))]
                    ),
                    Optional('ports'): [Or( # we do not support the long form as mappings
                        int,
                        And(str, Use(self.not_empty))
                    )],
                    Optional('depends_on'): Or(
                        dict,
                        [And(str, Use(self.not_empty))]
                    ),
                    Optional('deploy'):Or({
                        Optional('resources'): {
                            Optional('limits'): {
                                Optional('cpus'): Or(And(str, Use(self.not_empty)), float, int),
                                Optional('memory') : Or(And(str, Use(self.not_empty)), float, int),
                            }
                        }
                    }, None),
                    Optional('mem_limit'): Or(And(str, Use(self.not_empty)), float, int),
                    Optional('cpus') : Or(And(str, Use(self.not_empty)), float, int),
                    Optional('container_name'): And(str, Use(self.not_empty)),
                    Optional('shm_size'): Or(And(str, Use(self.not_empty)), float, int),
                    Optional('healthcheck'): {
                        Optional('test'): Or(list, And(str, Use(self.not_empty))),
                        Optional('interval'): And(str, Use(self.not_empty)),
                        Optional('timeout'): And(str, Use(self.not_empty)),
                        Optional('retries'): int,
                        Optional('start_period'): And(str, Use(self.not_empty)),
                        Optional('start_interval'): And(str, Use(self.not_empty)),
                        Optional('disable'): bool,
                    },
                    Optional('setup-commands'): [{
                        'command': And(str, Use(self.not_empty)),
                        Optional('detach'): bool,
                        Optional('shell'): And(str, Use(self.not_empty)),
                        Optional('shell-options'): Or(And(str, Use(self.not_empty)), [And(str, Use(self.not_empty))]), # empty list is allowed and disables all options
                    }],
                    Optional('volumes'): [And(str, Use(self.not_empty))],
                    Optional('folder-destination'):And(str, Use(self.not_empty)),
                    Optional('entrypoint'): Or(str, [str]), # can be empty!
                    Optional('command'): Or(And(str, Use(self.not_empty)), [And(str, Use(self.not_empty))]),
                    Optional('log-stdout'): bool,
                    Optional('log-stderr'): bool,
                    Optional('read-notes-stdout'): bool,
                    Optional('read-sci-stdout'): bool, # not supported anymore and now always on. kept for backwards compatibility
                    Optional('docker-run-args'): [And(str, Use(self.not_empty))],

                }
            },

             'flow': [{
                'name': And(str, Use(self.not_empty), Regex(r'^[\.\s0-9a-zA-Z_\(\)-]+$')),
                # container: null (YAML null) requests host execution, which is permission-gated in the ScenarioRunner
                'container': Or(None, And(str, Use(self.not_empty), Use(self.contains_no_invalid_chars))),
                Optional('hidden'): bool,
                'commands': [{
                    'type': Or('console', 'playwright'),
                    'command': And(str, Use(self.not_empty)),
                    Optional('detach'): bool,
                    Optional('note'): And(str, Use(self.not_empty)),
                    Optional('read-notes-stdout'): bool,
                    Optional('read-sci-stdout'): bool,
                    Optional('ignore-errors'): bool,
                    Optional('shell'): And(str, Use(self.not_empty)),
                    Optional('shell-options'): Or(And(str, Use(self.not_empty)), [And(str, Use(self.not_empty))]), # empty list is allowed and disables all options
                    Optional('log-stdout'): bool,
                    Optional('log-stderr'): bool,
                }],

            }],

            Optional('compose-file'): Use(self.validate_compose_include)
        }, ignore_extra_keys=bool(usage_scenario.get('ignore-unsupported-compose', False)))

        # First we check the general structure. Otherwise we later cannot even iterate over it
        try:
            usage_scenario_schema.validate(usage_scenario)
        except SchemaError as e: # This block filters out the too long error message that include the parsing structure

            error_message = e.autos

            if len(e.autos) >= 3:
                error_message = e.autos[2:]

            if 'Wrong key' in e.code:
                raise SchemaError(f"Your compose file does contain a key that GMT does not support - Please check if the container will still run as intended. If you want to ignore this error you can add the attribute `ignore-unsupported-compose: true` to your usage_scenario.yml\nError: {error_message}") from e

            raise SchemaError(error_message) from e


        # This check is necessary to do in a seperate pass. If tried to bake into the schema object above,
        # it will not know how to handle the value passed when it could be either a dict or list
        if 'networks' in usage_scenario:
            self.validate_networks_no_invalid_chars(usage_scenario['networks'])

        for key, custom_metric in usage_scenario.get('custom_metrics', {}).items():
            # SCI divides the carbon of a phase by the custom metric. This only makes sense for a quantity
            # that accumulates over the phase (requests served, items processed), not for an average or a state.
            if custom_metric.get('sci', False) and custom_metric.get('type', 'TOTAL') != 'TOTAL':
                raise SchemaError(f"Custom metric '{key}' has `sci: true` but type '{custom_metric['type']}'. SCI can only be calculated for custom metrics of type 'TOTAL'.")

        if 'volumes' in usage_scenario:
            self.validate_volumes(usage_scenario['volumes'])

        known_container_names = []
        for service_name, service in usage_scenario.get('services', {}).items():
            if 'container_name' in service:
                container_name = service['container_name']
            else:
                container_name = service_name

            if container_name in known_container_names:
                raise SchemaError(f"Container name '{container_name}' was already used. Please choose unique container names.")
            known_container_names.append(container_name)

            if 'image' not in service and 'build' not in service:
                raise SchemaError(f"The 'image' key for service '{service_name}' is required when 'build' key is not present.")
            if 'cmd' in service:
                raise SchemaError(f"The 'cmd' key for service '{service_name}' is not supported anymore. Please migrate to 'command'")


            for setup_command in service.get('setup-commands', []):
                if 'shell-options' in setup_command and 'shell' not in setup_command:
                    raise SchemaError(f"You have specified `shell-options` in a setup-command of service '{service_name}' but no `shell`. Options can only be passed when a shell is used.")

            if (cpus := service.get('cpus')) and (cpus_deploy := service.get('deploy', {}).get('resources', {}).get('limits', {}).get('cpus')):
                if cpus != cpus_deploy:
                    raise SchemaError('cpus service top level key and deploy.resources.limits.cpus must be identical')

            if (mem_limit := service.get('mem_limit')) and (mem_limit_deploy := service.get('deploy', {}).get('resources', {}).get('limits', {}).get('memory')):
                if mem_limit != mem_limit_deploy:
                    raise SchemaError('mem_limit service top level key and deploy.resources.limits.memory must be identical')

        known_flow_names = []
        for flow in usage_scenario['flow']:
            if flow['name'] in known_flow_names:
                raise SchemaError(f"The 'name' field in 'flow' must be unique. '{flow['name']}' was already used.")
            known_flow_names.append(flow['name'])

            runs_on_host = flow_runs_on_host(flow)

            if not runs_on_host and flow['container'] not in known_container_names:
                raise SchemaError(
                    f"Flow '{flow['name']}' references unknown container '{flow['container']}'."
                )

            for command in flow['commands']:
                if runs_on_host and command['type'] != 'console':
                    raise SchemaError(f"Flow '{flow['name']}' runs directly on the host (container: null) and only supports 'console' commands. Found command type: '{command['type']}'")

                if command.get('read-sci-stdout', False) and not command.get('log-stdout', True): # log-stdout is by default always on. This is why we set default to True
                    raise SchemaError(f"You have specified `read-sci-stdout` in flow {flow['name']} but set `log-stdout` to False, which prevents log capturing.")

                if command.get('read-notes-stdout', False) and not command.get('log-stdout', True): # log-stdout is by default always on. This is why we set default to True
                    raise SchemaError(f"You have specified `read-notes-stdout` in flow {flow['name']} but set `log-stdout` to False, which prevents log capturing.")

                if 'shell-options' in command:
                    if command['type'] != 'console':
                        raise SchemaError(f"You have specified `shell-options` in flow {flow['name']} for a command of type '{command['type']}'. This is only supported for commands of type 'console'.")
                    if 'shell' not in command:
                        raise SchemaError(f"You have specified `shell-options` in flow {flow['name']} but no `shell`. Options can only be passed when a shell is used.")


# if __name__ == '__main__':
#     import yaml

#     with open("test-file.yml", encoding='utf8') as f:
#         usage_scenario = yaml.safe_load(f)

#     SchemaChecker = SchemaChecker(validate_compose_flag=True)
#     SchemaChecker.check_usage_scenario(usage_scenario)
