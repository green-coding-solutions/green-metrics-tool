#!/usr/bin/env bash
set -euo pipefail

if [ -z "${1-}" ]; then
  echo "Please supply mode as first argument. Either 'ai' or 'website'"
  exit 1
fi


GMT_ROOT_DIR="$(cd "$(dirname "${0}")" && pwd)"

if [[ "$1" == "website" ]]; then
    if [ -z "${2-}" ]; then
      echo "Please supply the website as second argument with scheme. Example: https://www.example.com"
      exit 1
    fi

    if [[ -n "${3-}" && "${3-}" == '--quick' ]]; then
        python3 "${GMT_ROOT_DIR}/runner.py" --uri ${GMT_ROOT_DIR} --filename 'templates/website/usage_scenario.yml' --variable __GMT_VAR_PAGE__="${2}" --variable __GMT_VAR_SLEEP__=0 --dev-no-sleeps --dev-no-system-checks --dev-cache-build ${4-} ${5-} ${6-} ${7-} ${8-}
    else
        python3 "${GMT_ROOT_DIR}/runner.py" --uri ${GMT_ROOT_DIR} --filename 'templates/website/usage_scenario.yml' --variable __GMT_VAR_PAGE__="${2}" --variable __GMT_VAR_SLEEP__=5 ${3-} ${4-} ${5-} ${6-} ${7-} ${8-}
    fi

elif [[ "$1" == "ai" ]]; then
    if [ -z "${2-}" ]; then
      echo "Please supply the prompt as second argument in single quotes. Example: 'How cool is the GMT?' "
      exit 1
    fi
    # The template uses the external volume 'ollama' as persistent model cache. GMT never creates external volumes.
    # docker volume create is a no-op if the volume already exists
    docker volume create ollama > /dev/null
    if [[ -n "${3-}" && "${3-}" == '--quick' ]]; then
        python3 "${GMT_ROOT_DIR}/runner.py" --uri ${GMT_ROOT_DIR} --filename 'templates/ai/usage_scenario.yml' --variable __GMT_VAR_MODEL__="gemma3:1b" --variable __GMT_VAR_PROMPT__="${2}"  --dev-no-sleeps --dev-no-system-checks --dev-cache-build --allow-unsafe ${4-} ${5-} ${6-} ${7-} ${8-}
    else
        python3 "${GMT_ROOT_DIR}/runner.py" --uri ${GMT_ROOT_DIR} --filename 'templates/ai/usage_scenario.yml' --variable __GMT_VAR_MODEL__="gemma3:1b" --variable __GMT_VAR_PROMPT__="${2}" --allow-unsafe ${3-} ${4-} ${5-} ${6-} ${7-} ${8-}
    fi
else
    echo "Unknown mode ${1} - Only 'ai' and 'website' supported."
    exit 1
fi

