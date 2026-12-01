"use strict";
const GMT_MACHINES = JSON.parse(localStorage.getItem('gmt_machines')) || {}; // global variable. dynamically resolved via resolveMachinesToGlobalVariable

const escapeString = (string) =>{
    let my_string = String(string)
    const map = {
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#x27;'
    };
    const reg = /[&<>"']/ig;
    return my_string.replace(reg, (match) => map[match]);
}

// Run IDs are always UUIDs. Validate them before they are used in API paths or HTML
const isValidUUID = (value) => /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(String(value));

// Usage scenario variables named __GMT_VAR_SECRET_*__ hold secrets. The backend only ever hands us
// their encrypted value, so nothing sensitive can leak here - we still mask it, as showing a long
// ciphertext blob in a table label is noise and invites people to copy it around.
const SECRET_USAGE_SCENARIO_VARIABLE_REGEX = /^__GMT_VAR_SECRET_[\w]+__$/;

const isSecretUsageScenarioVariable = (key) => SECRET_USAGE_SCENARIO_VARIABLE_REGEX.test(key);

const displayUsageScenarioVariableValue = (key, value) => isSecretUsageScenarioVariable(key) ? '*****ENCRYPTED*****' : value;

const toHttpsUri = (uri) => {
    if (uri.startsWith('git@')) {
        return uri.replace(/^git@([^:]+):/, 'https://$1/').replace(/\.git$/, '');
    }
    if (uri.startsWith('ssh://')) {
        return uri.replace(/^ssh:\/\/(?:[^@]+@)?/, 'https://').replace(/\.git$/, '');
    }
    return uri;
};

// Platform path conventions:
//   type='commit': /commit/ (GitHub), /-/commit/ (GitLab), /commits/ (Bitbucket)
//   type='tree':   /tree/   (GitHub), /-/tree/   (GitLab), /src/     (Bitbucket)
// Returns null for non-HTTP URIs (e.g. local paths).
const getRepoRefUrl = (uri, type) => {
    const cleanUri = toHttpsUri(uri);
    if (!cleanUri.startsWith('http')) return null;
    if (type !== 'commit' && type !== 'tree') {
        console.error(`getRepoRefUrl: unknown type '${type}', expected 'commit' or 'tree'`);
        return '#broken-url';
    }
    let hostname;
    try {
        hostname = new URL(cleanUri).hostname.toLowerCase();
    } catch {
        return null;
    }
    const base = cleanUri.endsWith('.git') ? cleanUri.slice(0, -4) : cleanUri;
    if (hostname.includes('bitbucket')) {
        return base + (type === 'commit' ? '/commits/' : '/src/');
    }
    const pathSep = hostname.includes('gitlab') ? '/-/' : '/';
    return base + (type === 'commit' ? pathSep + 'commit/' : pathSep + 'tree/');
};

class APIHTTPError extends Error {
    constructor(status, message) {
        super(message);
        this.status = status;
    }
}

const date_options = {
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false
};

/*
    WebComponent function without ShadowDOM
    to expand the menu in the HTML pages
*/
class GMTMenu extends HTMLElement {
   connectedCallback() {
        const validActiveMenuKeys = new Set([
            'home',
            'scenario-runner',
            'runs-repos',
            'watchlist',
            'submit-software',
            'cluster-status',
            'eco-ci',
            'power-hog',
            'carbondb',
            'data-analysis',
            'authentication',
            'settings',
        ]);
        const configuredActiveMenuKey = this.getAttribute('data-active-item');
        const activeMenuKey = validActiveMenuKeys.has(configuredActiveMenuKey) ? configuredActiveMenuKey : 'home';
        const menuItemClass = (menuKey) => activeMenuKey === menuKey ? 'item active' : 'item';

        let html_content = `
        <div id="menu" class="ui inverted secondary pointing vertical menu">
            <div class="item-container">
                <a class="${menuItemClass('home')}" href="/index.html" aria-label="Home">
                    <b><i class="home icon"></i> Home</b>
                </a>`

        if (ACTIVATE_SCENARIO_RUNNER == true) {
            html_content += `
                <a class="${menuItemClass('scenario-runner')}" href="/runs.html" aria-label="ScenarioRunner"><b><i class="tachometer alternate left icon"></i> ScenarioRunner</b></a>
                <a class="${menuItemClass('runs-repos')}" href="/runs.html" aria-label="Runs / Repos">
                    ⮑&nbsp;&nbsp;<b><i class="code branch icon"></i> Runs / Repos</b>
                </a>
                <a class="${menuItemClass('watchlist')}" href="/watchlist.html" aria-label="Watchlist">
                    ⮑&nbsp;&nbsp;<b><i class="list icon"></i> Watchlist</b>
                </a>
                <a class="${menuItemClass('submit-software')}" href="/request.html" aria-label="Submit Software">
                    ⮑&nbsp;&nbsp;<b><i class="bullseye icon"></i> Submit Software</b>
                </a>
                <a class="${menuItemClass('cluster-status')}" href="/cluster-status.html" aria-label="Cluster Status">
                    ⮑&nbsp;&nbsp;<b><i class="database icon"></i> Cluster Status</b>
                </a>`;
        };

        if (ACTIVATE_ECO_CI == true) {
            html_content += `
                <a class="${menuItemClass('eco-ci')}" href="/ci-index.html" aria-label="Eco CI">
                    <b><i class="seedling icon"></i> Eco CI</b>
                </a>`;
        };

        if (ACTIVATE_POWER_HOG == true) {
            html_content += `
                <a class="${menuItemClass('power-hog')}" href="/hog.html" aria-label="Power HOG">
                    <b><i class="piggy bank icon"></i> Power HOG</b>
                </a>`;
        };

        if (ACTIVATE_CARBON_DB == true) {
            html_content += `
                <a class="${menuItemClass('carbondb')}" href="/carbondb.html" aria-label="CarbonDB">
                    <b><i class="balance scale icon"></i> CarbonDB</b>
                </a>`;
        };

        html_content += `
                <a class="${menuItemClass('data-analysis')}" href="/data-analysis.html" aria-label="Data Analysis">
                    <b><i class="chartline icon"></i> Data Analysis</b>
                </a>
                <a class="${menuItemClass('authentication')}" href="/authentication.html" aria-label="Authentication">
                    <b><i class="users icon"></i>Authentication</b>
                </a>
                <a class="${menuItemClass('settings')}" href="/settings.html" aria-label="Settings">
                    <b><i class="cogs icon"></i> Settings</b>
                </a>
            </div>`;

        const user_name = localStorage.getItem('user_name');
        if (user_name != null) {
            html_content += `
                <div class="sticky-container" style="width: 90%; margin: 20px auto;">
                    <span class="ui label"><i class="users icon"></i> User: ${escapeString(user_name)}</span>
                </div>`;
        }

        html_content += `
            <div class="sticky-container">
                <a href="https://www.green-coding.io">
                  <img class="ui fluid image menu-logo" src="/images/green-coding-menu-logo-2x.webp"
                       srcset="/images/green-coding-menu-logo.webp 1x,
                               /images/green-coding-menu-logo-2x.webp 2x"
                       alt="Green Coduing Solutions Logo">
                </a>
            </div>
        </div> <!-- end menu -->`;

        this.innerHTML = html_content;
    }
}
customElements.define('gmt-menu', GMTMenu);

// tricky to make this async as some other functions will depend on the value of the variable
// but if it is not set yet it will populate in a later call
// The cached names are used right away. They are refreshed once a day, as machines can be added or renamed
// and the visible machines depend on the logged in user
const GMT_MACHINES_CACHE_MAX_AGE_MS = 24 * 60 * 60 * 1000;
const resolveMachinesToGlobalVariable = async () => {
    const updated_at = Number(localStorage.getItem('gmt_machines_updated_at'));
    if (Object.keys(GMT_MACHINES).length > 0 && Date.now() - updated_at < GMT_MACHINES_CACHE_MAX_AGE_MS) return;

    // the user can log in or out in another tab while the request is pending. The result then belongs
    // to the previous user and must not be written to the cache, which clearCachedMachines() just emptied
    const authentication_token = localStorage.getItem('authentication_token');
    let machines = [];
    try {
        machines = (await makeAPICall('/v1/machines')).data;
    } catch (err) {
        if (!(err instanceof APIHTTPError && err.status === 204)) { // 204 = no machines visible. Cache must be emptied then
            console.error('Could not refresh machines. Using cached names', err);
            return;
        }
    }
    if (localStorage.getItem('authentication_token') !== authentication_token) return;
    // replaced in place, as GMT_MACHINES is a const that other scripts reference
    Object.keys(GMT_MACHINES).forEach(key => delete GMT_MACHINES[key]);
    machines.forEach(el => {
        GMT_MACHINES[el[0]] = el[1];
    })
    localStorage.setItem('gmt_machines', JSON.stringify(GMT_MACHINES));
    localStorage.setItem('gmt_machines_updated_at', String(Date.now()));
}

// Must be called when the user changes (login / logout), as the visible machines depend on the user.
// The next page load then fetches the machines of the new user
const clearCachedMachines = () => {
    localStorage.removeItem('gmt_machines');
    localStorage.removeItem('gmt_machines_updated_at');
}


const getClusterStatus = async (status_ok_selector, status_warning_selector) => {
    try {
        const cluster_status_data = await makeAPICall('/v1/cluster/status')

        const container = document.querySelector('.cluster-health-message.yellow #cluster-health-warnings');
        cluster_status_data.data.forEach(message => {
            container.insertAdjacentHTML('beforeend', `<p id="message-${message[0]}"><b>${new Date(message[3]).toLocaleDateString('sv-SE', date_options)}</b>: ${message[1]}</p>`);
        })
        document.querySelector('.cluster-health-message.yellow').style.display = 'flex'; // show

    } catch (err) {
        if (err instanceof APIHTTPError && err.status === 204) {
            document.querySelector('.cluster-health-message.success').style.display = 'flex'; // show
        } else {
            showNotification('Could not get cluster health status data from API', err); // no return as we want other calls to happen
        }
    }
}

const dateTimePicker = (days_before=30, url_params=null) => {

    $('#rangestart').calendar({
        type: 'date',
        endCalendar: $('#rangeend'),
        initialDate: (url_params['start_date'] != null) ? url_params['start_date'] : new Date((new Date()).setDate((new Date).getDate() - days_before)),
    });

    $('#rangeend').calendar({
        type: 'date',
        startCalendar: $('#rangestart'),
        initialDate: (url_params['end_date'] != null) ? url_params['end_date'] : new Date(),
    });

}

// no early return on URLSearchParams.size. Older browsers (Safari < 17, Chrome < 113) do not have it and all URL params would be ignored
const getURLParams = () => Object.fromEntries(new URLSearchParams(window.location.search).entries());

const getPretty = (metric_name, key)  => {
    if(metric_name.startsWith('custom_')) {
        if (key == 'source') return 'User supplied';
        if (key == 'clean_name') return metric_name.replace(/^custom_/, '').replace(/_sci_global$/, ' (SCI)').split('_').map(e => e.charAt(0).toUpperCase() + e.slice(1)).join(' ');
        if (key == 'explanation') return metric_name.endsWith('sci_global') ? 'SCI (Software Carbon Intensity) derived from user supplied custom metric' : 'User supplied custom metric';
    } else if (METRIC_MAPPINGS[metric_name] == null || METRIC_MAPPINGS[metric_name][key] == null) {
        console.log(metric_name, ' is undefined in METRIC_MAPPINGS or has no key');
        return `${metric_name}_${key}`;
    }
    return METRIC_MAPPINGS[metric_name][key];
}

// We are using now the STDDEV of the sample for two reasons:
// It is required by the Blue Angel for Software
// We got many debates that in cases where the average is only estimated through measurements and is not absolute
// one MUST use the sample STDDEV.
// Still one could argue that one does not want to characterize the measured software but rather the measurement setup
// it is safer to use the sample STDDEV as it is always higher
const calculateStatistics = (data) => {
    const getNumericValue = (entry) => {
        if (Array.isArray(entry?.value)) return entry.value[1];
        if (entry?.value != null) return entry.value;
        return entry;
    }
    let sum = null;
    let stddev = null;
    let mean = null;
    sum = data.reduce((sum, value) => sum + getNumericValue(value), 0)
    mean = sum / data.length;
    if (data.length < 2) {
        stddev = 0
    } else {
        stddev = Math.sqrt(data.reduce((sum, value) => sum + Math.pow(getNumericValue(value) - mean, 2), 0) / (data.length - 1) );
    }
    const stddev_rel = (stddev / mean) * 100;

    return [ mean, stddev, sum, stddev_rel ];
}


const replaceRepoIcon = (uri) => {

  uri = toHttpsUri(String(uri))
  if(!uri.startsWith('http')) return escapeString(uri); // ignore filesystem paths, but escape them for HTML

  let url;
  try {
    url = new URL(uri);
  } catch (error) {
    // If URL parsing fails (malicious or malformed URI), safely escape and return
    return escapeString(uri);
  }

  let iconClass = "";
  switch (url.host) {
    case "github.com":
    case "www.github.com":
      iconClass = "github";
      break;
    case "bitbucket.com":
    case "www.bitbucket.com":
      iconClass = "bitbucket";
      break;
    case "gitlab.com":
    case "www.gitlab.com":
      iconClass = "gitlab";
      break;
    default:
      return escapeString(uri);
  }
  return `<i class="icon ${iconClass}"></i>` + escapeString(url.pathname + url.search + url.hash);
};

const createExternalIconLink = (url) => {
    // Build a safe external icon link. toHttpsUri only normalises SSH/git@ prefixes; it does NOT strip
    // HTML-attribute-breaking chars like ", so the href value still requires escapeString.
    // The startsWith('http') check restricts the protocol but does not on its own prevent attribute breakout.
    const httpsUrl = url ? toHttpsUri(url) : url;
    if (httpsUrl && httpsUrl.startsWith('http')) {
        return `<a href="${escapeString(httpsUrl)}" target="_blank"><i class="icon external alternate"></i></a>`;
    }
    return '';
}

const showNotification = (message_title, message_text, type='error') => {
    if (typeof message_text === 'object') console.log(message_text); // this is most likey an error. We need it in the console

    const message = typeof message_text === 'string' ? message_text : (message_text instanceof Error ? message_text.message : JSON.stringify(message_text));
    $('body')
      .toast({
        class: type,
        showProgress: 'top',
        position: 'top right',
        displayTime: 5000,
        title: message_title,
        message: message,
        preserveHTML: false, // title and message can contain user input (URL params, API errors). Render as text only
    });
    return;
}

const copyToClipboard = async (e) => {
  e.preventDefault();

  if (!navigator?.clipboard?.writeText) {
    alert('Clipboard API not supported');
    return;
  }

  try {
    const htmlContent = e.currentTarget.previousElementSibling.innerHTML;
    await navigator.clipboard.writeText(htmlContent);
  } catch (err) {
    alert('Failed to copy HTML content to clipboard!');
  }
};

const dateToYMD = (date, short=false, no_break=false) => {
    let day = date.getDate().toString().padStart(2, '0');
    let month = (date.getMonth() + 1).toString().padStart(2, '0'); //Month from 0 to 11
    let hours = date.getHours().toString().padStart(2, '0');
    let minutes = date.getMinutes().toString().padStart(2, '0');
    let offset = date.getTimezoneOffset();
    offset = offset < 0 ? `+${-offset/60}` : -offset/60;

    if(short) return `${date.getFullYear().toString()}-${month}-${day}`;
    const breaker = (no_break === true) ? '' : '<br>';
    return ` ${date.getFullYear()}-${month}-${day} ${breaker} ${hours}:${minutes} UTC${offset}`;
}


async function makeAPICall(path, values=null, force_authentication_token=null, force_put=false) {

    let options = {}
    if(values != null ) {
        options = {
            method: "POST",
            body: JSON.stringify(values),
            headers: {
                'Content-Type': 'application/json'
            },
        }
        if (force_put == true) {
            options.method = 'PUT';
        }
    }  else {
        options = { method: 'GET', headers: {} }
    }

    if (force_authentication_token != null && force_authentication_token != '') {
        options.headers['X-Authentication'] = force_authentication_token;
    } else {
        const authentication_token = localStorage.getItem('authentication_token');
        if (authentication_token != null && authentication_token != '') {
            options.headers['X-Authentication'] = authentication_token;
        }
    }

    let json_response = null;
    let _http_status = null;
    if(localStorage.getItem('remove_idle') === 'true') path += (path.includes('?') ? '&' : '?') + 'remove_idle=true'

    await fetch(API_URL + path, options)
    .then(response => {
        _http_status = response.status;
        if (response.status === 204) {
            // 204 responses use no body, so json() call would fail
            throw new APIHTTPError(204, 'No data to display. API returned empty response (HTTP 204)')
        }
        if (response.status === 202) {
            return
        }

        if (response.status === 409) {
            throw new APIHTTPError(409, 'Endpoint cannot handle request. Please redirect request.')
        }

        return response.json()
    })
    .then(my_json => {
        if (my_json != null && my_json.success != true) {
            if (Array.isArray(my_json.err) && my_json.err.length !== 0)
                throw new APIHTTPError(_http_status, my_json.err[0]?.msg)
            else
                throw new APIHTTPError(_http_status, my_json.err)
        }
        json_response = my_json
    })
    return json_response;
};

/* Menu toggling */
let openMenu = function(){
    $(this).removeClass('closed').addClass('opened');
    $('#menu').removeClass('closed').addClass('opened');
    $('#main').removeClass('closed').addClass('opened');
    setTimeout(function(){window.dispatchEvent(new Event('resize'))}, 500) // needed for the graphs to resize
    localStorage.setItem('menu_closed', false)

}

let closeMenu = function(){
    $(this).removeClass('opened').addClass('closed');
    $('#menu').removeClass('opened').addClass('closed');
    $('#main').removeClass('opened').addClass('closed');
    setTimeout(function(){window.dispatchEvent(new Event('resize'))}, 500) // needed for the graphs to resize
    localStorage.setItem('menu_closed', true)
}

async function sortDate() {
    const button = document.querySelector('#sort-button')
    button.removeEventListener('click', sortDate);
    button.addEventListener('click', sortName);
    button.innerHTML = '<i class="font icon"></i>Sort name';
    await getRepositories('date');
}

async function sortName() {
    const button = document.querySelector('#sort-button')
    button.removeEventListener('click', sortName);
    button.addEventListener('click', sortDate);
    button.innerHTML = '<i class="clock icon"></i>Sort date';
    await getRepositories('name');
}

const numberFormatter = new Intl.NumberFormat('en-US', {
  style: 'decimal', // You can also use 'currency', 'percent', or 'unit'
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const numberFormatterLong = new Intl.NumberFormat('en-US', {
  style: 'decimal',
  minimumFractionDigits: 2,
  maximumFractionDigits: 4,
});

const showHiddenPhaseTab = (el) => {
    if (el.currentTarget.classList.contains('hidden-phase-tab')) {
        el.currentTarget.querySelector('.hidden-phase-name').classList.remove('hidden');
    } else {
        document.querySelectorAll('.hidden-phase-name').forEach(matched_el => {
            matched_el.classList.add('hidden');
        })
    }
}

const fetchTimelineNotes = async (run_id) => {
    let notes = null;
    try {
        notes = await makeAPICall('/v1/notes/' + run_id)
    } catch (err) {
        if (!(err instanceof APIHTTPError && err.status === 204)) { // 204 = run has no notes. Not an error
            showNotification('Could not get notes data from API', err);
        }
    }
    return notes?.data;
}

const fetchWarningsForRuns = async (run_ids) => {
    // requests run in parallel. Promise.all keeps the order of run_ids
    const warnings_per_run = await Promise.all(run_ids.map(async (run_id) => {
        try {
            const data = await makeAPICall('/v1/warnings/' + run_id);
            return data?.data ?? [];
        } catch (err) {
            if (err instanceof APIHTTPError && err.status === 204) {
                console.log('No warnings where present in API response. Skipping error as this is allowed case.')
            } else {
                showNotification('Could not get warnings data from API', err);
            }
            return [];
        }
    }));
    return warnings_per_run.flat();
};

// fills the #run-warnings box. Identical warnings of multiple runs are only shown once
const fillWarnings = (warnings) => {
    if (!warnings || warnings.length === 0) return;
    const warnings_texts = warnings.map(sub => sub[1]);
    const unique_warnings = [...new Set(warnings_texts)];

    const container = document.querySelector('#run-warnings');
    const ul = container.querySelector('ul');
    unique_warnings.forEach(w => {
        ul.insertAdjacentHTML('beforeend', `<li>${escapeString(w)}</li>`);
    });
    container.classList.remove('hidden');
};


if (localStorage.getItem('closed_descriptions') == null) {
    localStorage.setItem('closed_descriptions', '');
}

$(document).ready(() => {
    $(document).on('click','#menu-toggle.closed', openMenu);
    $(document).on('click','#menu-toggle.opened', closeMenu);

    if ($(window).width() < 960 || localStorage.getItem('menu_closed') === 'true') {
        $('#menu-toggle').removeClass('opened').addClass('closed');
        $('#menu').removeClass('opened').addClass('closed');
        $('#main').removeClass('opened').addClass('closed');
    }

    $("body").removeClass("preload"); // activate tranisition CSS properties again

    // A page can have multiple descriptions. They are stored by their id so closing one does not hide the others.
    // Descriptions without id (and entries stored before) fall back to the page path
    const descriptionKey = (el) => {
        const id = el.closest('.ui')?.id;
        return id ? `${window.location.pathname}#${id}` : window.location.pathname;
    };
    $('.close').on('click', function() {
        $(this).closest('.ui').transition('fade');
        // read fresh, so closing a second description on the same page does not overwrite the first one
        localStorage.setItem('closed_descriptions', `${localStorage.getItem('closed_descriptions')},${descriptionKey(this)}`)
    });

    const closed_descriptions = localStorage.getItem('closed_descriptions').split(',');
    document.querySelectorAll('i.close.icon').forEach(el => {
        // exact match. Substring would match the root path "/" in every stored path
        if (closed_descriptions.includes(descriptionKey(el)) || closed_descriptions.includes(window.location.pathname)) {
            el.closest('.ui').remove();
        }
    })
    resolveMachinesToGlobalVariable();
});
