#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdint.h>
#include <inttypes.h>
#include <string.h>
#include <termios.h>
#include <unistd.h>
#include <stdlib.h>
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

// read both import-active energy counters in one frame here, so 16 byte
const unsigned char f511_read_import_active_energy[] = { 0x41, 0x00, 0x2E, 0x4E, 16 };
// read system configuration register
const unsigned char f511_read_system_configuration[] = { 0x41, 0x00, 0xA0, 0x4E, 4 };
// read Range1 (0x00AE) and Range2 (0x00BE) in separate frames
const unsigned char f511_read_range1[] = { 0x41, 0x00, 0xAE, 0x4E, 4 };
const unsigned char f511_read_range2[] = { 0x41, 0x00, 0xBE, 0x4E, 4 };

#define MCP_EXPECTED_VOLTAGE_RANGE 18u
#define MCP_EXPECTED_CURRENT_RANGE 12u
#define MCP_DEFAULT_POWER_RANGE 6u

// least significant bit first. So 0x01 0x00 will set to 0x0001
// the accumulation interval is 2^N*(1/f). f is typically 50 Hz. So N=1 would equal to 40ms max resolution
// although 2^0 can be technically set we see that the powerfactor then gets calculated wrongly and
// sometimes even a negative active power will be reported. This seems to be an undersampling issue.
// setting N = 1 should be the smallest value
// factory default is N = 4. It is unclear if this has any accuracy benefit since it was used in factory calibration.

// We deliberately do not read the Active Power register (0x0016). It only holds the average of the last computation cycle
// (2^N line cycles). Reading it every 100 ms thus only looks at 40 ms of each interval and misses the rest. Loads that
// fluctuate within a few line cycles (e.g. a PSU at light load) get aliased and even averages over whole phases wander.
// The energy counters (0x002E) instead accumulate the energy of every computation cycle without gaps (Datasheet 5.6).
// This is why -p derives the power from the difference of two energy readings.
// Caveat: The counter only moves at the end of a computation cycle. A reading thus always covers a whole number of
// cycles (2 or 3 with N = 1 and 100 ms intervals) while the time between two readings does not. Single power values
// jitter by up to +/- 1 cycle / interval (~ +/- 20 % at 100 ms, ~ +/- 4 % at 1000 ms). Energy and averages are exact.

// 0x41 instructs to set address pointer for next command; 00A8 is regi register for Accumulation Interval
#define MCP_ACCUMULATION_INTERVAL_N 1u // also part of the energy scale, see MCP_ENERGY_COUNT_UW
const unsigned char f511_set_accumulation_interval[] = { 0x41, 0x00, 0xA8, 0x4D, 2, MCP_ACCUMULATION_INTERVAL_N, 0x00 };

/* This variable ist just global for consitency with our other metric_provider source files */
static unsigned int msleep_time=1000;
static unsigned int line_frequency=50; // in Hz

enum mcp_states { init, wait_ack, get_len, get_data, validate_checksum };

#define MCP_POWER_RANGE_SHIFT (19u - MCP_DEFAULT_POWER_RANGE)

// Line frequencies we accept for -f
#define MCP_MIN_LINE_FREQUENCY 45u
#define MCP_MAX_LINE_FREQUENCY 65u

// Scale of the energy counters. The MCP39F511N datasheet does not document it. The datasheet of the sibling chip MCP39F511
// (DS20005393B, 5.6) states a default resolution of 1 mWh.
// Comparing the counter with the Active Power register shows that the chip adds (Active Power in 10 mW) / 1125 at the end of
// every computation cycle. This is exactly 1 mWh per count for the factory default N = 4 at 50 Hz (cycles of 320 ms).
// We assume that the 1125 is fixed and does not depend on the length of the cycle. One count at power range 19 is then the
// energy of 11.25 W over one computation cycle:
//
//    E [J] = raw * 11.25 W * (2^N / line frequency) / 2^(19 - power range)
//
// At 50 Hz one count is thus 0.45 J for N = 1 and 3.6 J (1 mWh) for N = 4.
// Caveat: Only N = 1 at 50 Hz is backed by measurements. Other values for N and the line frequency are extrapolated
#define MCP_ENERGY_COUNT_UW 11250000u

static uint64_t energy_raw_to_uj(uint64_t raw)
{
    __uint128_t numerator = ((__uint128_t)raw * MCP_ENERGY_COUNT_UW) << MCP_ACCUMULATION_INTERVAL_N;
    __uint128_t denominator = (__uint128_t)line_frequency << MCP_POWER_RANGE_SHIFT;
    return (uint64_t)((numerator + denominator / 2) / denominator);
}

// Same scaling as energy_raw_to_uj, divided by the elapsed time. Done in one 128-bit division so that
// no resolution is lost by converting the energy delta to uJ first
static uint64_t energy_delta_to_uw(uint64_t energy_delta_raw, uint64_t time_delta_us)
{
    __uint128_t numerator = ((__uint128_t)energy_delta_raw * MCP_ENERGY_COUNT_UW * 1000000u) << MCP_ACCUMULATION_INTERVAL_N;
    __uint128_t denominator = ((__uint128_t)time_delta_us * line_frequency) << MCP_POWER_RANGE_SHIFT;
    return (uint64_t)((numerator + denominator / 2) / denominator);
}

static int64_t timeval_to_us(const struct timeval *tv)
{
    return (int64_t)tv->tv_sec * 1000000 + tv->tv_usec;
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



int f511_get_energy(uint64_t *ch1, uint64_t *ch2, int fd)
{
    int res;
    unsigned char reply[40];

    res = mcp_cmd((unsigned char *)&f511_read_import_active_energy,
            sizeof(f511_read_import_active_energy), (unsigned char *)&reply, fd);
    if (res > 0) {
        // debug
        //for (size_t i = 0; i < 16; i++) {
        //    printf("%02x ", (unsigned char)reply[i]);
        //}
        // printf("\n");

        // Raw counts. For the conversion see MCP_ENERGY_COUNT_UW
        *ch1 = parse_le64(reply);
        *ch2 = parse_le64(reply + 8);
        return 0;
    } else {
        return -1;
    }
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

// Reads the import active energy counter of channel 1 and the time right after the reading
static int read_energy(int fd, uint64_t *energy_raw, int64_t *time_us)
{
    uint64_t energy_data[2];
    struct timeval now;

    if (f511_get_energy(&energy_data[0], &energy_data[1], fd) != 0) {
        fprintf(stderr, "Error. Could not read the MCP energy counter\n");
        return -1;
    }
    get_time(&now);

    *energy_raw = energy_data[0];
    *time_us = timeval_to_us(&now);
    return 0;
}

static int energy_readings_to_uw(uint64_t previous_energy_raw, int64_t previous_time_us, uint64_t energy_raw, int64_t time_us, uint64_t *power_uw)
{
    if (energy_raw < previous_energy_raw) {
        fprintf(stderr, "Error. MCP energy counter went backwards from %" PRIu64 " to %" PRIu64 ". Was energy counting reset by another process?\n", previous_energy_raw, energy_raw);
        return -1;
    }
    if (time_us <= previous_time_us) {
        fprintf(stderr, "Error. Time did not advance between two MCP energy readings: %" PRId64 " -> %" PRId64 "\n", previous_time_us, time_us);
        return -1;
    }

    *power_uw = energy_delta_to_uw(energy_raw - previous_energy_raw, (uint64_t)(time_us - previous_time_us));
    return 0;
}

int main(int argc, char **argv) {

    int c;
    bool check_system_flag = false;
    bool dump_range_registers = false;
    bool oneshot = false;
    bool power_mode = false;
    int fd;
    uint64_t energy_raw;
    uint64_t previous_energy_raw = 0;
    int64_t time_us;
    int64_t previous_time_us = 0;
    uint64_t power_uw;
    uint64_t value;


    while ((c = getopt (argc, argv, "hi:f:dcpox")) != -1) {
        switch (c) {
        case 'h':
            printf("Usage: %s [-h] [-i milliseconds] [-f hertz] [-c] [-p] [-o] [-x]\n\n",argv[0]);
            printf("By default the cumulative import-active energy counter is output in uJ\n\n");
            printf("\t-h      : displays this help\n");
            printf("\t-i      : specifies the milliseconds sleep time that will be slept between measurements\n");
            printf("\t-f      : line frequency of the power grid in Hz (%u-%u). Default is 50\n", MCP_MIN_LINE_FREQUENCY, MCP_MAX_LINE_FREQUENCY);
            printf("\t-c      : check system and exit\n");
            printf("\t-p      : output the average power in uW between two energy counter readings, -i milliseconds apart\n");
            printf("\t-o      : Output only one value and exit (One-Shot). The energy counter is read twice, -i milliseconds apart\n");
            printf("\t-x      : dump Range1 (0x00AE) and Range2 (0x00BE) register contents and exit\n");
            printf("\n");
            exit(0);
        case 'i':
            msleep_time = parse_int(optarg);
            break;
        case 'f':
            line_frequency = parse_int(optarg);
            if (line_frequency < MCP_MIN_LINE_FREQUENCY || line_frequency > MCP_MAX_LINE_FREQUENCY) {
                fprintf(stderr, "Error. Line frequency must be between %u and %u Hz but was %u\n", MCP_MIN_LINE_FREQUENCY, MCP_MAX_LINE_FREQUENCY, line_frequency);
                exit(-1);
            }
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
        default:
            fprintf(stderr,"Unknown option %c\n",c);
            exit(-1);
        }
    }

    static char stdout_buffer[65536]; // fully buffered, as we fflush() once per sample. 64 KiB fit ~600-2000 lines
    setvbuf(stdout, stdout_buffer, _IOFBF, sizeof(stdout_buffer));

    fd = f511_init("/dev/ttyACM0");

    if(fd < 0) {
        fprintf(stderr, "Error. Connection could not be opened\n");
        return -1;
    }
    else if(check_system_flag) {
        exit(0);
    }

    if (dump_range_registers) {
        f511_dump_range_registers(fd);
        close(fd);
        return 0;
    }

    f511_check_range_registers(fd);

    // The first reading is not output. Right after f511_init enabled energy counting it is still 0, as no computation
    // cycle has finished yet. With -p it is only the reference for the first power value
    if (read_energy(fd, &previous_energy_raw, &previous_time_us) != 0) {
        close(fd);
        return 1;
    }
    while (1) {
        usleep(msleep_time*1000);
        if (read_energy(fd, &energy_raw, &time_us) != 0) {
            close(fd);
            return 1;
        }
        if (power_mode) {
            if (energy_readings_to_uw(previous_energy_raw, previous_time_us, energy_raw, time_us, &power_uw) != 0) {
                close(fd);
                return 1;
            }
            value = power_uw;
        } else {
            value = energy_raw_to_uj(energy_raw);
        }
        if (oneshot) {
            printf("%" PRIu64 "\n", value);
            break;
        }
        printf("%" PRId64 " %" PRIu64 "\n", time_us, value);
        fflush(stdout); // write the complete sample in one write() call
        previous_energy_raw = energy_raw;
        previous_time_us = time_us;
    }

    close(fd);

    return 0;
}
