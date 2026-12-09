import math

# numpy / scipy are imported inside the functions and not at module level, as this module is pulled in by
# lib/validate.py, which cron/client.py imports. The long-running client should not carry these libraries
# as they would inflate the GMT Overhead of all following measurements. See lib/process_isolation.py

def prediction_interval_p_value(previous_values, new_value):
    '''
    Is a single new observation consistent with the previous ones?

    This is a two-sided prediction-interval t-test for a single new observation:
      t = (x_new - mean_prev) / (stddev_prev * sqrt(1 + 1/n_prev)), dof = n_prev - 1

    scipy.stats.ttest_1samp(previous, x_new) must NOT be used here: it treats x_new as a known
    population mean and uses stddev_prev / sqrt(n_prev), which inflates t by sqrt(n_prev + 1)
    and flags ~50% of unchanged runs as significant already for n_prev = 9

    Returns the p-value or None if the test is undefined (less than 2 previous values or all values identical)
    '''
    import numpy as np # pylint: disable=import-outside-toplevel
    import scipy.stats # pylint: disable=import-outside-toplevel

    n_prev = len(previous_values)
    if n_prev < 2:
        return None

    # We are using the STDDEV of the sample. See comment in api/api_helpers.py::add_phase_stats_statistics
    stddev_prev = np.std(previous_values, ddof=1).item()
    diff = new_value - np.mean(previous_values).item()

    if stddev_prev > 0:
        t_value = diff / (stddev_prev * math.sqrt(1 + 1/n_prev))
        return scipy.stats.t.sf(abs(t_value), n_prev - 1).item() * 2
    if diff != 0:
        return 0.0 # previous values have no spread at all, so any deviation is significant
    return None # all values identical: test is undefined
