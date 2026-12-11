#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <stdio.h>
#include <stdint.h>
#include <inttypes.h>
#include <string.h>
#include <termios.h>
#include <unistd.h>
#include <stdlib.h>
#include <sys/file.h>
#include <sys/time.h>
#include <time.h>
#include <stdbool.h>
#include "gmt-lib.h"
#include "mcp_com.h"

/*
    This file is mostly copied from https://github.com/osmhpi/pinpoint/blob/master/src/data_sources/mcp_com.c
    Credits to Sven Köhler and the OSM group from the HPI

    In case the file is not original work: Possible prior origins of the file are unknown. However it is an implementation
    of the protocol defined here:
    - https://www.microchip.com/en-us/development-tool/ADM00706
    - https://ww1.microchip.com/downloads/aemDocuments/documents/OTH/ProductDocuments/DataSheets/20005473B.pdf
*/

// read only the import-active energy counter of channel 1 (8 byte). Channel 2 is not used and would only make every read of
// the step search (see below) longer
const unsigned char f511_read_import_active_energy_ch1[] = { 0x41, 0x00, 0x2E, 0x4E, 8 };
// read the Line Frequency register (u16 in mHz, Datasheet 5.1.1)
const unsigned char f511_read_line_frequency[] = { 0x41, 0x00, 0x08, 0x4E, 2 };
// read system configuration register
const unsigned char f511_read_system_configuration[] = { 0x41, 0x00, 0xA0, 0x4E, 4 };
// read Range1 (0x00AE) and Range2 (0x00BE) in separate frames
const unsigned char f511_read_range1[] = { 0x41, 0x00, 0xAE, 0x4E, 4 };
const unsigned char f511_read_range2[] = { 0x41, 0x00, 0xBE, 0x4E, 4 };

#define MCP_EXPECTED_VOLTAGE_RANGE 18u
#define MCP_EXPECTED_CURRENT_RANGE 12u
#define MCP_DEFAULT_POWER_RANGE 6u

// the accumulation interval is 2^N*(1/f): one computation cycle. f is typically 50 Hz. So N=2 equals 80 ms (66.7 ms at 60 Hz)
// although 2^0 can be technically set we see that the powerfactor then gets calculated wrongly and
// sometimes even a negative active power will be reported. This seems to be an undersampling issue.
// factory default is N = 4. It is unclear if this has any accuracy benefit since it was used in factory calibration.
// We use N = 2. Every output line is locked to a step of the energy counter (see below), so -i must be a whole number of
// these cycles
#define MCP_ACCUMULATION_INTERVAL_N 2u

// We deliberately do not read the Active Power register (0x0016). It only holds the average of the last computation cycle
// (2^N line cycles). Reading it at fixed intervals thus only looks at one cycle of each interval and misses the rest. Loads
// that fluctuate within a few line cycles (e.g. a PSU at light load) get aliased and even averages over whole phases wander.
// The energy counters (0x002E) instead accumulate the energy of every computation cycle without gaps (Datasheet 5.6).
//
// Lock-step sampling: The counter only moves at the end of a computation cycle, and the device cannot tell the host when
// that happened: the UART protocol is command / response only and no status bit or event pin signals new data. Reading
// the counter at fixed intervals would thus cover a varying number of cycles per reading (2 or 3 cycles of 40 ms in
// 100 ms) and single values would jitter by up to +/- 1 cycle (~ +/- 20 %).
// Instead the provider locks every line to a counter step: it predicts the next step from the last one and the cycle length
// (from the Line Frequency register), starts reading LOCK_LEAD_US before it and then reads every LOCK_POLL_PAUSE_US until
// the counter changes. A line thus holds the energy of exactly -i / cycle cycles. Its timestamp is the middle of the window
// in which the step happened. Unlike our other providers this one does not sleep a fixed interval, but aligns to the device.
// A missed step is a hard error, as GMT wants exact measurements. The provider exits if:
// - no step is found from LOCK_LEAD_US before until half a cycle after the predicted time. E.g. the provider woke up too
//   late and the step had already passed, or the load is below the No-Load Threshold (1 W by default, Datasheet 5.6.1)
// - the window that contains the step is not shorter than half a cycle (e.g. a read hung)
// - the number of cycles since the last line is not exactly -i / cycle

// 0x41 instructs to set address pointer for next command; 00A8 is regi register for Accumulation Interval
// least significant bit first. So 0x02 0x00 will set to 0x0002
const unsigned char f511_set_accumulation_interval[] = { 0x41, 0x00, 0xA8, 0x4D, 2, MCP_ACCUMULATION_INTERVAL_N, 0x00 };

#define LOCK_LEAD_US 10000 // start reading this long before the predicted step. This is the tolerance for waking up late
#define LOCK_POLL_PAUSE_US 2000 // pause between two reads while waiting for the step. A read itself takes ~2 ms
// Longer than the longest possible cycle (N = 4 at 45 Hz: 356 ms). Right after f511_init changed N the device may still
// finish a cycle of the old length
#define LOCK_ANCHOR_TIMEOUT_US 1000000
#define LOCK_ANCHOR_ATTEMPTS 4
#define LINE_FREQUENCY_REFRESH_US 1000000 // the mains frequency drifts slowly. Re-read it about once per second
#define MCP_MIN_LINE_FREQUENCY_MHZ 45000u
#define MCP_MAX_LINE_FREQUENCY_MHZ 65000u
#define FIND_STEP_TIMEOUT -2

/* This variable ist just global for consitency with our other metric_provider source files */
static unsigned int msleep_time=1000;
static bool verbose = false;

enum mcp_states { init, wait_ack, get_len, get_data, validate_checksum };

#define MCP_POWER_RANGE_SHIFT (19u - MCP_DEFAULT_POWER_RANGE)

static uint64_t energy_raw_to_uj(uint64_t raw)
{
    return (uint64_t)(((__uint128_t)raw * 1000000u + ((__uint128_t)1 << (MCP_POWER_RANGE_SHIFT - 1))) >> MCP_POWER_RANGE_SHIFT);
}

// Same scaling as energy_raw_to_uj, divided by the elapsed time. Done in one 128-bit division so that
// no resolution is lost by converting the energy delta to uJ first
static uint64_t energy_delta_to_uw(uint64_t energy_delta_raw, uint64_t time_delta_us)
{
    __uint128_t numerator = (__uint128_t)energy_delta_raw * 1000000u * 1000000u;
    __uint128_t denominator = (__uint128_t)time_delta_us << MCP_POWER_RANGE_SHIFT;
    return (uint64_t)((numerator + denominator / 2) / denominator);
}

static int64_t timeval_to_us(const struct timeval *tv)
{
    return (int64_t)tv->tv_sec * 1000000 + tv->tv_usec;
}

static uint16_t parse_le16(const unsigned char *buf)
{
    return (uint16_t)(((uint16_t)buf[1] << 8) | (uint16_t)buf[0]);
}

static uint32_t parse_le32(const unsigned char *buf)
{
    return ((uint32_t)buf[3] << 24)
        | ((uint32_t)buf[2] << 16)
        | ((uint32_t)buf[1] << 8)
        | (uint32_t)buf[0];
}

static uint64_t parse_le64(const unsigned char *buf)
{
    return ((uint64_t)buf[7] << 56)
        | ((uint64_t)buf[6] << 48)
        | ((uint64_t)buf[5] << 40)
        | ((uint64_t)buf[4] << 32)
        | ((uint64_t)buf[3] << 24)
        | ((uint64_t)buf[2] << 16)
        | ((uint64_t)buf[1] << 8)
        | (uint64_t)buf[0];
}

int init_serial(const char *port, int baud)
{
    struct termios tty;
    int fd;

    fd = open(port, O_RDWR | O_NOCTTY | O_SYNC);
    if (fd < 0) {
        return -1;
    }

    // A second process on the same port (e.g. the -c check of another GMT run) would flush the tty and interleave its
    // frames with ours, so the running provider gets garbled replies. flock instead of TIOCEXCL, as the latter does not
    // stop root and this binary runs setuid root
    if (flock(fd, LOCK_EX | LOCK_NB) != 0) {
        fprintf(stderr, "Error. %s is in use by another process (%s). Is another MCP provider running?\n", port, strerror(errno));
        close(fd);
        return -1;
    }

    if (tcgetattr(fd, &tty) < 0) {
        return -1;
    }

    cfsetospeed(&tty, (speed_t) baud);
    cfsetispeed(&tty, (speed_t) baud);

    tty.c_cflag |= (CLOCAL | CREAD);    /* ignore modem controls */
    tty.c_cflag &= ~CSIZE;
    tty.c_cflag |= CS8;    /* 8-bit characters */
    tty.c_cflag &= ~PARENB;    /* no parity bit */
    tty.c_cflag &= ~CSTOPB;    /* only need 1 stop bit */
    tty.c_cflag &= ~CRTSCTS;    /* no hardware flowcontrol */

    /* setup for non-canonical mode */
    tty.c_iflag &=
        ~(IGNBRK | BRKINT | PARMRK | ISTRIP | INLCR | IGNCR | ICRNL | IXON);
    tty.c_lflag &= ~(ECHO | ECHONL | ICANON | ISIG | IEXTEN);
    tty.c_oflag &= ~OPOST;

    /* fetch bytes as they become available, but wait at most 1 s for each byte. With VMIN > 0 read() would block
       forever if the device stops answering. With VMIN = 0 it returns 0 after VTIME tenths of a second instead */
    tty.c_cc[VMIN] = 0;
    tty.c_cc[VTIME] = 10;

    if (tcsetattr(fd, TCSANOW, &tty) != 0) {
        return -1;
    }
    return fd;
}

int mcp_cmd(unsigned char *cmd, unsigned int cmd_length, unsigned char *reply, int fd)
{
    int CMD_MAX_PACKET_LEN = 80;
    unsigned char buf[80];
    unsigned char command_packet[CMD_MAX_PACKET_LEN];
    int rdlen;
    uint8_t len;
    uint8_t i;
    uint8_t checksum = 0;
    uint8_t datap = 0;
    uint8_t expected_len = 0;
    // Local, so every command starts parsing fresh. A global state would keep e.g. get_data after a timeout and
    // then misinterpret the reply of the next command
    enum mcp_states mcp_state = wait_ack;

    // the cmd has a length. Now we create a command_packet with an initializer (0xa5 + length + cmd + checksum), which
    // makes it in the end cmd_length + 3
    command_packet[0] = 0xa5;
    command_packet[1] = cmd_length + 3; // cmd_length gets extended by 3 byte for the command packet

    if (cmd_length > CMD_MAX_PACKET_LEN - 3) {
        fprintf(stderr, "Error: cmd_length was %d but should be < %d\n", cmd_length, CMD_MAX_PACKET_LEN);
        return -1;
    }

    // only write here cmd_length lenght as this is the actual length we have
    // copy it in starting from the 2nd position in the char array, since first two are taken for initialize and length
    memcpy(command_packet + 2, cmd, cmd_length);
    for (i = 0; i < cmd_length + 2; i++) { // here we do not need to iterate to cmd_length+3 since we are just bulding the last element
        checksum += command_packet[i];
    }
    command_packet[i] = checksum;
    tcflush(fd, TCIOFLUSH);
    // here we still have to write the +3 lenght, as this is how we now sized the command_packet
    len = write(fd, command_packet, cmd_length + 3);
    if (len != cmd_length + 3) {
        return -1;
    }
    tcdrain(fd);
    expected_len = 0;
    if ((command_packet[5] == 0x44)
        || (command_packet[5] == 0x52)
        || (command_packet[5] == 0x4E)) {
        expected_len = command_packet[6] + 3;
    }
    while (1) {
        rdlen = read(fd, buf, 1);
        if (rdlen == 0) { // VTIME elapsed without a byte
            fprintf(stderr, "Error: No reply from MCP device within 1 s\n");
            return -1;
        } else if (rdlen < 0) {
            if (errno == EINTR) continue;
            fprintf(stderr, "Error: Reading from MCP device failed: %s\n", strerror(errno));
            return -1;
        }
        switch (mcp_state) {
        case wait_ack:
            if (buf[0] == 0x06) {
                /* Only read commands will return more than an ACK */
                if ((command_packet[5] == 0x44)
                    || (command_packet[5] == 0x52)
                    || (command_packet[5] == 0x4e)) {
                    mcp_state = get_len;
                } else {
                    return 0;
                }
            }
            break;
        case get_len:
            len = buf[0];
            if ((expected_len != 0) && (len != expected_len)) {
                mcp_state = wait_ack;
                return -1;
            }
            mcp_state = get_data;
            break;
        case get_data:
            reply[datap++] = buf[0];
            if ((datap + 2) == (len - 1)) {
                mcp_state = validate_checksum;
            }
            break;
        case validate_checksum:
            mcp_state = wait_ack;
            checksum = 0x06 + len;
            for (i = 0; i < (len - 3); i++) {
                checksum += reply[i];
            }
            if (checksum == buf[0]) {
                return len - 3;
            } else {
                return -1;
            }
            break;
        default:
            mcp_state = wait_ack;
        }

    }
}



int f511_get_energy_ch1(uint64_t *ch1, int fd)
{
    int res;
    unsigned char reply[40];

    res = mcp_cmd((unsigned char *)&f511_read_import_active_energy_ch1,
            sizeof(f511_read_import_active_energy_ch1), (unsigned char *)&reply, fd);
    if (res > 0) {
        // debug
        //for (size_t i = 0; i < 8; i++) {
        //    printf("%02x ", (unsigned char)reply[i]);
        //}
        // printf("\n");

        // Important
        // The reason WHY we need to divide by 2 here is unknown.
        // When using the Windows tool to check the register the value on our test system is shown at 18-19 for one second interval
        // However without the divison on our Linux systems we see outputs 36-38 which is pretty much exact twice the power
        // As said, unknown why that is, but we assume the Windows testing tool from Microchip to be the gold standard.
        *ch1 = parse_le64(reply) / 2;
        return 0;
    } else {
        return -1;
    }
}

int f511_get_line_frequency(uint16_t *line_frequency_mhz, int fd)
{
    int res;
    unsigned char reply[8];

    res = mcp_cmd((unsigned char *)&f511_read_line_frequency,
            sizeof(f511_read_line_frequency), (unsigned char *)&reply, fd);
    if (res != 2) {
        return -1;
    }
    *line_frequency_mhz = parse_le16(reply);
    return 0;
}


int f511_set_energy_counting(int fd, bool enable_energy)
{
    unsigned char reply[8];
    unsigned char write_cmd[] = { 0x41, 0x00, 0xA0, 0x4D, 4, 0x00, 0x00, 0x00, 0x00 };
    uint32_t system_configuration;
    int res;

    res = mcp_cmd((unsigned char *)&f511_read_system_configuration,
            sizeof(f511_read_system_configuration), (unsigned char *)&reply, fd);
    if (res != 4) {
        return -1;
    }

    system_configuration = parse_le32(reply);
    if (enable_energy) {
        system_configuration |= (1u << 8) | (1u << 9);
    } else {
        system_configuration &= ~((1u << 8) | (1u << 9));
    }

    write_cmd[5] = system_configuration & 0xFF;
    write_cmd[6] = (system_configuration >> 8) & 0xFF;
    write_cmd[7] = (system_configuration >> 16) & 0xFF;
    write_cmd[8] = (system_configuration >> 24) & 0xFF;

    res = mcp_cmd(write_cmd, sizeof(write_cmd), (unsigned char *)&reply, fd);
    if (res < 0) {
        return -1;
    }

    return 0;
}

int f511_get_range_registers(uint32_t *range1, uint32_t *range2, int fd)
{
    int res;
    unsigned char reply[8];

    res = mcp_cmd((unsigned char *)&f511_read_range1,
            sizeof(f511_read_range1), (unsigned char *)&reply, fd);
    if (res != 4) {
        return -1;
    }
    *range1 = parse_le32(reply);

    res = mcp_cmd((unsigned char *)&f511_read_range2,
            sizeof(f511_read_range2), (unsigned char *)&reply, fd);
    if (res != 4) {
        return -1;
    }
    *range2 = parse_le32(reply);

    return 0;
}

int f511_set_range_registers(uint32_t range1, uint32_t range2, int fd)
{
    unsigned char reply[8];
    unsigned char write_range1[] = { 0x41, 0x00, 0xAE, 0x4D, 4, 0x00, 0x00, 0x00, 0x00 };
    unsigned char write_range2[] = { 0x41, 0x00, 0xBE, 0x4D, 4, 0x00, 0x00, 0x00, 0x00 };
    int res;

    write_range1[5] = range1 & 0xFFu;
    write_range1[6] = (range1 >> 8) & 0xFFu;
    write_range1[7] = (range1 >> 16) & 0xFFu;
    write_range1[8] = (range1 >> 24) & 0xFFu;

    write_range2[5] = range2 & 0xFFu;
    write_range2[6] = (range2 >> 8) & 0xFFu;
    write_range2[7] = (range2 >> 16) & 0xFFu;
    write_range2[8] = (range2 >> 24) & 0xFFu;

    res = mcp_cmd(write_range1, sizeof(write_range1), (unsigned char *)&reply, fd);
    if (res < 0) {
        return -1;
    }

    res = mcp_cmd(write_range2, sizeof(write_range2), (unsigned char *)&reply, fd);
    if (res < 0) {
        return -1;
    }

    return 0;
}

int f511_set_power_range_registers(uint8_t power_range, int fd)
{
    uint32_t range1;
    uint32_t range2;
    int res;

    res = f511_get_range_registers(&range1, &range2, fd);
    if (res != 0) {
        return -1;
    }

    range1 = (range1 & ~(0xFFu << 16)) | ((uint32_t)power_range << 16);
    range2 = (range2 & ~(0xFFu << 16)) | ((uint32_t)power_range << 16);
    return f511_set_range_registers(range1, range2, fd);
}

void f511_dump_range_registers(int fd)
{
    uint32_t range1;
    uint32_t range2;
    int res;

    res = f511_get_range_registers(&range1, &range2, fd);
    if (res != 0) {
        fprintf(stderr, "Error. Could not read Range registers\n");
        exit(-1);
    }

    printf("Range1 (0x00AE): 0x%08" PRIX32 "\n", range1);
    printf("  Voltage: %" PRIu32 "\n", range1 & 0xFFu);
    printf("  Current1: %" PRIu32 "\n", (range1 >> 8) & 0xFFu);
    printf("  Power1: %" PRIu32 "\n", (range1 >> 16) & 0xFFu);

    printf("Range2 (0x00BE): 0x%08" PRIX32 "\n", range2);
    printf("  Current2: %" PRIu32 "\n", (range2 >> 8) & 0xFFu);
    printf("  Power2: %" PRIu32 "\n", (range2 >> 16) & 0xFFu);

}

void f511_check_range_registers(int fd)
{
    uint32_t range1;
    uint32_t range2;
    int res;

    res = f511_get_range_registers(&range1, &range2, fd);
    if (res != 0) {
        fprintf(stderr, "Error. Could not read Range registers\n");
        exit(-1);
    }

    if ( (range1 & 0xFFu) != MCP_EXPECTED_VOLTAGE_RANGE) {
        fprintf(stderr, "Voltage range register was not expected %u but %d\n", MCP_EXPECTED_VOLTAGE_RANGE, range1 & 0xFFu);
        exit(-1);
    }
    if ( ((range1 >> 8) & 0xFFu) != MCP_EXPECTED_CURRENT_RANGE) {
        fprintf(stderr, "Current1 range register was not expected %u but %d\n", MCP_EXPECTED_CURRENT_RANGE, (range1 >> 8) & 0xFFu);
        exit(-1);
    }
    if ( ((range1 >> 16) & 0xFFu) != MCP_DEFAULT_POWER_RANGE) {
        fprintf(stderr, "Power1 range register was not expected %u but %d\n", MCP_DEFAULT_POWER_RANGE, (range1 >> 16) & 0xFFu);
        exit(-1);
    }

    if ( ((range2 >> 8) & 0xFFu) != MCP_EXPECTED_CURRENT_RANGE) {
        fprintf(stderr, "Current2 range register was not expected %u but %d\n", MCP_EXPECTED_CURRENT_RANGE, (range2 >> 8) & 0xFFu);
        exit(-1);
    }

    if ( ((range2 >> 16) & 0xFFu) != MCP_DEFAULT_POWER_RANGE) {
        fprintf(stderr, "Power2 range register was not expected %u but %d\n", MCP_DEFAULT_POWER_RANGE, (range2 >> 16) & 0xFFu);
        exit(-1);
    }
}

int f511_init(const char *port)
{
    unsigned char reply[80];
    int res;
    int fd;

    fd = init_serial(port, B115200);

    if (fd < 0) {
        fprintf(stderr, "Error. init_serial was not 0 but %d\n", fd);
        return -1;
    }
    res = mcp_cmd((unsigned char *)f511_set_accumulation_interval,
            sizeof(f511_set_accumulation_interval),
            (unsigned char *)&reply, fd);
    if(res < 0) {
        fprintf(stderr, "Error. res was not 0 but %d\n", res);
        return -1;
    }

    res = f511_set_power_range_registers(MCP_DEFAULT_POWER_RANGE, fd);
    if (res < 0) {
        fprintf(stderr, "Error. Could not set MCP power range registers\n");
        return -1;
    }

    res = f511_set_energy_counting(fd, true);
    if (res < 0) {
        fprintf(stderr, "Error. Could not enable MCP energy counting\n");
        return -1;
    }

    return fd;
}

static int64_t now_us(void)
{
    struct timeval now;

    get_time(&now);
    return timeval_to_us(&now);
}

static void sleep_us(int64_t duration_us)
{
    struct timespec remaining;

    if (duration_us <= 0) {
        return;
    }
    remaining.tv_sec = (time_t)(duration_us / 1000000);
    remaining.tv_nsec = (long)(duration_us % 1000000) * 1000;
    while (nanosleep(&remaining, &remaining) == -1 && errno == EINTR) {
        // interrupted by a signal: sleep the rest
    }
}

typedef struct {
    unsigned int energy_reads;
    unsigned int line_frequency_reads;
    int64_t serial_us; // time spent in serial transactions
    int64_t woke_late_us; // how much later than planned the first read of the step search started
} poll_stats_t;

typedef struct {
    int64_t start_us; // right before the request was sent
    int64_t end_us; // right after the reply was received
    uint64_t energy_raw;
} energy_reading_t;

typedef struct {
    int64_t time_us; // estimated time of the step: the middle of the window
    int64_t window_us; // the step happened somewhere within this window
    uint64_t energy_raw; // the counter right after the step
} counter_step_t;

static int read_energy(int fd, energy_reading_t *reading, poll_stats_t *stats)
{
    reading->start_us = now_us();
    if (f511_get_energy_ch1(&reading->energy_raw, fd) != 0) {
        fprintf(stderr, "Error. Could not read the MCP energy counter\n");
        return -1;
    }
    reading->end_us = now_us();

    stats->energy_reads++;
    stats->serial_us += reading->end_us - reading->start_us;
    return 0;
}

// A computation cycle is 2^N line cycles. The Line Frequency register is updated every computation cycle
static int read_cycle_us(int fd, int64_t *cycle_us, uint16_t *line_frequency_mhz, poll_stats_t *stats)
{
    int64_t start_us = now_us();

    if (f511_get_line_frequency(line_frequency_mhz, fd) != 0) {
        fprintf(stderr, "Error. Could not read the MCP line frequency\n");
        return -1;
    }
    if (stats != NULL) {
        stats->line_frequency_reads++;
        stats->serial_us += now_us() - start_us;
    }

    if (*line_frequency_mhz < MCP_MIN_LINE_FREQUENCY_MHZ || *line_frequency_mhz > MCP_MAX_LINE_FREQUENCY_MHZ) {
        fprintf(stderr, "Error. MCP line frequency was %u.%03u Hz, but must be within 45 - 65 Hz\n",
            *line_frequency_mhz / 1000u, *line_frequency_mhz % 1000u);
        return -1;
    }

    *cycle_us = ((int64_t)(1u << MCP_ACCUMULATION_INTERVAL_N) * 1000000000 + *line_frequency_mhz / 2) / *line_frequency_mhz;
    return 0;
}

// Every line holds a whole number of computation cycles, so -i must be one (within 5 %)
static int get_cycles_per_line(int64_t cycle_us, uint16_t line_frequency_mhz, int64_t *cycles_per_line)
{
    int64_t interval_us = (int64_t)msleep_time * 1000;
    int64_t lower = interval_us / cycle_us;

    *cycles_per_line = (interval_us + cycle_us / 2) / cycle_us;
    if (*cycles_per_line < 1 || llabs(*cycles_per_line * cycle_us - interval_us) * 20 > interval_us) {
        if (lower < 1) {
            lower = 1;
        }
        fprintf(stderr, "Error. -i %u ms is not a whole number of MCP computation cycles of %" PRId64 " us (2^%u line cycles at %u.%03u Hz). Every line is locked to a step of the energy counter, so use e.g. -i %" PRId64 " or -i %" PRId64 "\n",
            msleep_time, cycle_us, MCP_ACCUMULATION_INTERVAL_N, line_frequency_mhz / 1000u, line_frequency_mhz % 1000u,
            (lower * cycle_us + 500) / 1000, ((lower + 1) * cycle_us + 500) / 1000);
        return -1;
    }
    return 0;
}

// Reads the energy counter from first_read_us on, with LOCK_POLL_PAUSE_US between two reads, until it changes. The step
// then lies between the start of the last read that still returned the old value and the end of the first read that
// returned the new one. Returns FIND_STEP_TIMEOUT once a read that ended after deadline_us still returned the old value.
// With --verbose every read is printed relative to reference_us (the predicted step or the start of the search)
static int find_step(int fd, int64_t first_read_us, int64_t deadline_us, int64_t reference_us, counter_step_t *step, poll_stats_t *stats)
{
    energy_reading_t previous;
    energy_reading_t current;

    sleep_us(first_read_us - now_us());
    if (read_energy(fd, &previous, stats) != 0) {
        return -1;
    }
    stats->woke_late_us = previous.start_us - first_read_us;
    if (verbose) {
        fprintf(stderr, "verbose:   read at %+7" PRId64 " us took %5" PRId64 " us: %" PRIu64 " (first read, %" PRId64 " us later than planned)\n",
            previous.start_us - reference_us, previous.end_us - previous.start_us, previous.energy_raw, stats->woke_late_us);
    }

    while (1) {
        if (previous.end_us > deadline_us) {
            return FIND_STEP_TIMEOUT;
        }
        sleep_us(LOCK_POLL_PAUSE_US);
        if (read_energy(fd, &current, stats) != 0) {
            return -1;
        }
        if (current.energy_raw < previous.energy_raw) {
            fprintf(stderr, "Error. MCP energy counter went backwards from %" PRIu64 " to %" PRIu64 ". Was energy counting reset by another process?\n", previous.energy_raw, current.energy_raw);
            return -1;
        }
        if (verbose) {
            fprintf(stderr, "verbose:   read at %+7" PRId64 " us took %5" PRId64 " us: %" PRIu64 " %s\n",
                current.start_us - reference_us, current.end_us - current.start_us, current.energy_raw,
                current.energy_raw != previous.energy_raw ? "STEP" : "unchanged");
        }
        if (current.energy_raw != previous.energy_raw) {
            step->window_us = current.end_us - previous.start_us;
            step->time_us = previous.start_us + step->window_us / 2;
            step->energy_raw = current.energy_raw;
            return 0;
        }
        previous = current;
    }
}

// Finds two steps one computation cycle apart and returns the second one. A single step is no reliable reference: right
// after f511_init changed N or enabled energy counting the device may still finish a cycle of the old length
static int find_anchor(int fd, int64_t cycle_us, counter_step_t *anchor)
{
    counter_step_t previous_step = { 0 };
    counter_step_t step;
    poll_stats_t stats;
    int64_t start_us;
    int res;

    for (int attempt = 0; attempt <= LOCK_ANCHOR_ATTEMPTS; attempt++) {
        memset(&stats, 0, sizeof(stats));
        start_us = now_us();
        res = find_step(fd, start_us, start_us + LOCK_ANCHOR_TIMEOUT_US, start_us, &step, &stats);
        if (res == FIND_STEP_TIMEOUT) {
            fprintf(stderr, "Error. The MCP energy counter did not move within %d ms. Is the load below the No-Load Threshold (1 W by default)?\n", LOCK_ANCHOR_TIMEOUT_US / 1000);
            return -1;
        } else if (res != 0) {
            return -1;
        }
        if (verbose) {
            fprintf(stderr, "verbose: anchor step at %" PRId64 " (%" PRId64 " us after the search started), window %" PRId64 " us, %u reads, serial busy %" PRId64 " us\n",
                step.time_us, step.time_us - start_us, step.window_us, stats.energy_reads, stats.serial_us);
        }
        if (attempt > 0
            && llabs(step.time_us - previous_step.time_us - cycle_us) < cycle_us / 4
            && step.window_us < cycle_us / 2
            && previous_step.window_us < cycle_us / 2) {
            *anchor = step;
            return 0;
        }
        previous_step = step;
    }

    fprintf(stderr, "Error. Could not find two MCP energy counter steps one computation cycle (%" PRId64 " us) apart\n", cycle_us);
    return -1;
}

int main(int argc, char **argv) {

    int c;
    bool check_system_flag = false;
    bool dump_range_registers = false;
    bool oneshot = false;
    bool power_mode = false;
    int fd;
    int res;
    uint16_t line_frequency_mhz;
    int64_t cycle_us;
    int64_t cycles_per_line;
    int64_t line_frequency_read_us;
    int64_t predicted_us;
    int64_t cycles;
    counter_step_t last_step;
    counter_step_t step;
    poll_stats_t stats;
    uint64_t value;
    enum { OPT_VERBOSE = 256 };
    static const struct option long_options[] = {
        { "verbose", no_argument, NULL, OPT_VERBOSE },
        { NULL, 0, NULL, 0 }
    };


    while ((c = getopt_long(argc, argv, "hi:dcpox", long_options, NULL)) != -1) {
        switch (c) {
        case 'h':
            printf("Usage: %s [-h] [-i milliseconds] [-c] [-p] [-o] [-x] [--verbose]\n\n",argv[0]);
            printf("Every line is locked to a step of the import-active energy counter and holds the energy in uJ of the\n");
            printf("computation cycles (2^%u line cycles) since the previous line\n\n", MCP_ACCUMULATION_INTERVAL_N);
            printf("\t-h        : displays this help\n");
            printf("\t-i        : interval in milliseconds. Must be a whole number of computation cycles (e.g. 80 ms at 50 Hz, 66.7 ms at 60 Hz)\n");
            printf("\t-c        : check system and exit. Also checks that -i is a whole number of computation cycles\n");
            printf("\t-p        : output the average power in uW of the cycles since the previous line instead of the energy\n");
            printf("\t-o        : Output only one value without timestamp and exit (One-Shot)\n");
            printf("\t-x        : dump Range1 (0x00AE) and Range2 (0x00BE) register contents and exit\n");
            printf("\t--verbose : print every read of the step search and the polling overhead of every line to stderr.\n");
            printf("\t            For manual runs only: GMT fails a run on any output to stderr\n");
            printf("\n");
            exit(0);
        case 'i':
            msleep_time = parse_int(optarg);
            break;
        case 'c':
            check_system_flag = true;
            break;
        case 'p':
            power_mode = true;
            break;
        case 'o':
            oneshot = true;
            break;
        case 'x':
            dump_range_registers = true;
            break;
        case OPT_VERBOSE:
            verbose = true;
            break;
        default:
            fprintf(stderr,"Unknown option %c\n",c);
            exit(-1);
        }
    }

    static char stdout_buffer[65536]; // fully buffered, as we fflush() once per sample. 64 KiB fit ~600-2000 lines
    setvbuf(stdout, stdout_buffer, _IOFBF, sizeof(stdout_buffer));
    // --verbose output is collected and written once per line, so that printing it barely delays the reads it reports
    static char stderr_buffer[65536];
    if (verbose) {
        setvbuf(stderr, stderr_buffer, _IOFBF, sizeof(stderr_buffer));
    }

    fd = f511_init("/dev/ttyACM0");

    if(fd < 0) {
        fprintf(stderr, "Error. Connection could not be opened\n");
        return -1;
    }
    else if(check_system_flag) {
        // Also check -i, so that a sampling rate that is no whole number of computation cycles fails before the run
        if (read_cycle_us(fd, &cycle_us, &line_frequency_mhz, NULL) != 0
            || get_cycles_per_line(cycle_us, line_frequency_mhz, &cycles_per_line) != 0) {
            close(fd);
            return 1;
        }
        exit(0);
    }

    if (dump_range_registers) {
        f511_dump_range_registers(fd);
        close(fd);
        return 0;
    }

    f511_check_range_registers(fd);

    if (read_cycle_us(fd, &cycle_us, &line_frequency_mhz, NULL) != 0
        || get_cycles_per_line(cycle_us, line_frequency_mhz, &cycles_per_line) != 0) {
        close(fd);
        return 1;
    }
    if (verbose) {
        fprintf(stderr, "verbose: line frequency %u.%03u Hz, N = %u: computation cycle %" PRId64 " us. -i %u: %" PRId64 " cycle(s) per line. Lead %d us, pause between reads %d us\n",
            line_frequency_mhz / 1000u, line_frequency_mhz % 1000u, MCP_ACCUMULATION_INTERVAL_N, cycle_us, msleep_time,
            cycles_per_line, LOCK_LEAD_US, LOCK_POLL_PAUSE_US);
    }

    if (find_anchor(fd, cycle_us, &last_step) != 0) {
        close(fd);
        return 1;
    }
    line_frequency_read_us = last_step.time_us;
    if (verbose) {
        fflush(stderr);
    }

    while (1) {
        memset(&stats, 0, sizeof(stats));

        // Right after the last step, so that this read does not fall into the step search
        if (last_step.time_us - line_frequency_read_us >= LINE_FREQUENCY_REFRESH_US) {
            if (read_cycle_us(fd, &cycle_us, &line_frequency_mhz, &stats) != 0) {
                close(fd);
                return 1;
            }
            line_frequency_read_us = last_step.time_us;
        }

        predicted_us = last_step.time_us + cycles_per_line * cycle_us;
        res = find_step(fd, predicted_us - LOCK_LEAD_US, predicted_us + cycle_us / 2, predicted_us, &step, &stats);
        if (res == FIND_STEP_TIMEOUT) {
            fprintf(stderr, "Error. Missed an MCP energy counter step: no step from %d us before until %" PRId64 " us after the predicted time. The first read started %" PRId64 " us later than planned. If that is more than %d us the step had already passed. Otherwise the load might be below the No-Load Threshold (1 W by default)\n",
                LOCK_LEAD_US, cycle_us / 2, stats.woke_late_us, LOCK_LEAD_US);
            close(fd);
            return 1;
        } else if (res != 0) {
            close(fd);
            return 1;
        }

        cycles = (step.time_us - last_step.time_us + cycle_us / 2) / cycle_us;
        if (step.window_us >= cycle_us / 2 || cycles != cycles_per_line) {
            fprintf(stderr, "Error. Missed an MCP energy counter step: %" PRId64 " cycle(s) since the last line instead of %" PRId64 ", step window %" PRId64 " us (must be below %" PRId64 " us)\n",
                cycles, cycles_per_line, step.window_us, cycle_us / 2);
            close(fd);
            return 1;
        }

        if (power_mode) {
            value = energy_delta_to_uw(step.energy_raw - last_step.energy_raw, (uint64_t)(cycles_per_line * cycle_us));
        } else {
            // difference of the converted counters, so that the rounding does not add up over many lines
            value = energy_raw_to_uj(step.energy_raw) - energy_raw_to_uj(last_step.energy_raw);
        }

        if (oneshot) {
            printf("%" PRIu64 "\n", value);
        } else {
            printf("%" PRId64 " %" PRIu64 "\n", step.time_us, value);
        }
        fflush(stdout); // write the complete sample in one write() call

        if (verbose) {
            fprintf(stderr, "verbose: line at %" PRId64 ": step %+" PRId64 " us from the prediction, window %" PRId64 " us, %u reads + %u line frequency reads, serial busy %" PRId64 " us = %.1f %% of the line\n",
                step.time_us, step.time_us - predicted_us, step.window_us, stats.energy_reads, stats.line_frequency_reads,
                stats.serial_us, 100.0 * (double)stats.serial_us / (double)(cycles_per_line * cycle_us));
            if (stats.line_frequency_reads > 0) {
                fprintf(stderr, "verbose: line frequency %u.%03u Hz: computation cycle %" PRId64 " us\n",
                    line_frequency_mhz / 1000u, line_frequency_mhz % 1000u, cycle_us);
            }
            fflush(stderr);
        }

        if (oneshot) {
            break;
        }
        last_step = step;
    }

    close(fd);

    return 0;
}
