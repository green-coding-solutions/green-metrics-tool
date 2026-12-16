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

// we read both channels in one frame here, so 8 byte
const unsigned char f511_read_active_power[] = { 0x41, 0x0, 0x16, 0x4E, 8 };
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
// setting N = 1 should be the smallest value. We set N = 1 for -i 40 and N = 2 for -i 80
// factory default is N = 4. It is unclear if this has any accuracy benefit since it was used in factory calibration.

// The Active Power register only holds the average of the last accumulation interval. To not miss or double count one we
// read in lock-step with the device: It cannot signal an update, so we poll until the register value changes.
#define MCP_POLL_PAUSE_US 2000
// No update within the interval + this margin is a hard error. Must stay well below one interval so no update can be skipped
#define MCP_UPDATE_MARGIN_US 10000
// Longest possible accumulation interval is 356 ms (N = 4 at 45 Hz). It might still be running when we set a new N
#define MCP_SETTLE_US 400000

/* This variable ist just global for consitency with our other metric_provider source files */
static unsigned int msleep_time=80;
static bool verbose = false;

enum mcp_states { init, wait_ack, get_len, get_data, validate_checksum };

#define MCP_POWER_RANGE_SHIFT (19u - MCP_DEFAULT_POWER_RANGE)

static uint32_t parse_le32(const unsigned char *buf)
{
    return ((uint32_t)buf[3] << 24)
        | ((uint32_t)buf[2] << 16)
        | ((uint32_t)buf[1] << 8)
        | (uint32_t)buf[0];
}

int init_serial(const char *port, int baud)
{
    struct termios tty;
    int fd;

    fd = open(port, O_RDWR | O_NOCTTY | O_SYNC);
    if (fd < 0) {
        return -1;
    }

    // A second process on the same port (e.g. the -c check of another GMT run) would garble our replies and could change N.
    // flock instead of TIOCEXCL, as the latter does not stop root and this binary runs setuid root
    if (flock(fd, LOCK_EX | LOCK_NB) != 0) {
        fprintf(stderr, "Error. Could not lock %s (%s). Is another MCP provider running?\n", port, strerror(errno));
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



int f511_get_power(uint32_t *ch1, uint32_t *ch2, int fd)
{
    int res;
    unsigned char reply[40];
    res = mcp_cmd((unsigned char *)&f511_read_active_power,
            sizeof(f511_read_active_power), (unsigned char *)&reply, fd);
    if (res > 0) {
        *ch1 = parse_le32(reply);
        *ch2 = parse_le32(reply + 4);
        return 0;
    } else {
        return -1;
    }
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

static int64_t monotonic_us(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000 + ts.tv_nsec / 1000;
}

// Polls until the power of channel 1 differs from the supplied one. Then updates power and last_update_us
// extra_polls is the number of reads that still returned the old value
static int f511_wait_for_power_update(uint32_t *power, int64_t *last_update_us, unsigned int *extra_polls, int fd)
{
    uint32_t power_data[2]; // The MCP has two outlets where you can measure.
    int64_t now_us;

    *extra_polls = 0;
    while (1) {
        if (f511_get_power(&power_data[0], &power_data[1], fd) != 0) {
            fprintf(stderr, "Error. Could not read MCP power register\n");
            return -1;
        }
        now_us = monotonic_us();
        if (now_us - *last_update_us > (int64_t)msleep_time * 1000 + MCP_UPDATE_MARGIN_US) {
            fprintf(stderr, "Error. No update of the MCP power register detected in time. Last update was %" PRId64 " us ago, but interval is %u ms\n", now_us - *last_update_us, msleep_time);
            return -1;
        }
        if (power_data[0] != *power) {
            *power = power_data[0];
            *last_update_us = now_us;
            return 0;
        }
        (*extra_polls)++;
        usleep(MCP_POLL_PAUSE_US);
    }
}

int f511_init(const char *port, uint8_t accumulation_interval_n)
{
    // 0x41 instructs to set address pointer for next command; 00A8 is regi register for Accumulation Interval
    unsigned char set_accumulation_interval[] = { 0x41, 0x00, 0xA8, 0x4D, 2, accumulation_interval_n, 0x00 };
    unsigned char reply[80];
    int res;
    int fd;

    fd = init_serial(port, B115200);

    if (fd < 0) {
        fprintf(stderr, "Error. init_serial was not 0 but %d\n", fd);
        return -1;
    }
    res = mcp_cmd(set_accumulation_interval,
            sizeof(set_accumulation_interval),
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

    return fd;
}

int main(int argc, char **argv) {

    int c;
    bool check_system_flag = false;
    bool dump_range_registers = false;
    bool oneshot = false;
    struct timeval now;
    int fd;
    int result;
    uint32_t power_data[2]; // The MCP has two outlets where you can measure.
    int64_t last_update_us;
    int64_t previous_update_us;
    unsigned int extra_polls;
    static const struct option long_options[] = {
        { "verbose", no_argument, NULL, 'v' },
        { NULL, 0, NULL, 0 }
    };


    while ((c = getopt_long(argc, argv, "hi:dcox", long_options, NULL)) != -1) {
        switch (c) {
        case 'h':
            printf("Usage: %s [-h] [-m]\n\n",argv[0]);
            printf("\t-h      : displays this help\n");
            printf("\t-i      : measurement interval in milliseconds. Only 40 and 80 (default) are allowed. Also sets the accumulation interval of the MCP\n");
            printf("\t-c      : check system and exit\n");
            printf("\t-o      : Output only current value and exit (One-Shot)\n");
            printf("\t-x      : dump Range1 (0x00AE) and Range2 (0x00BE) register contents and exit\n");
            printf("\t--verbose : print the number of extra polls per line to stderr. For manual runs only: GMT fails a run on any output to stderr\n");
            printf("\n");
            exit(0);
        case 'i':
            msleep_time = parse_int(optarg);
            break;
        case 'c':
            check_system_flag = true;
            break;
        case 'o':
            oneshot = true;
            break;
        case 'x':
            dump_range_registers = true;
            break;
        case 'v':
            verbose = true;
            break;
        default:
            fprintf(stderr,"Unknown option %c\n",c);
            exit(-1);
        }
    }

    if (msleep_time != 40 && msleep_time != 80) {
        fprintf(stderr, "Error. -i must be 40 or 80 but was %u\n", msleep_time);
        exit(-1);
    }

    static char stdout_buffer[65536]; // fully buffered, as we fflush() once per sample. 64 KiB fit ~600-2000 lines
    setvbuf(stdout, stdout_buffer, _IOFBF, sizeof(stdout_buffer));

    fd = f511_init("/dev/ttyACM0", msleep_time == 40 ? 1 : 2);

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

    if (!oneshot) {
        usleep(MCP_SETTLE_US);
    }

    last_update_us = monotonic_us();
    result = f511_get_power(&power_data[0], &power_data[1], fd);
    if(result != 0) {
        fprintf(stderr, "Error. Result was not 0 but %d\n", result);
        close(fd);
        return 1;
    }

    if (oneshot) {
        printf("%" PRIu64 "\n", (uint64_t)(((uint64_t)power_data[0] * 10000u + (1ull << (MCP_POWER_RANGE_SHIFT - 1))) >> MCP_POWER_RANGE_SHIFT));
    } else {
        while (1) {
            previous_update_us = last_update_us;
            result = f511_wait_for_power_update(&power_data[0], &last_update_us, &extra_polls, fd);
            if(result != 0) {
                close(fd);
                return 1;
            }
            get_time(&now);

            printf("%ld%06ld %" PRIu64 "\n", now.tv_sec, now.tv_usec, (uint64_t)(((uint64_t)power_data[0] * 10000u + (1ull << (MCP_POWER_RANGE_SHIFT - 1))) >> MCP_POWER_RANGE_SHIFT));
            fflush(stdout); // write the complete sample in one write() call
            if (verbose) {
                fprintf(stderr, "verbose: %u extra polls, %" PRId64 " us since last update\n", extra_polls, last_update_us - previous_update_us);
            }
            usleep(msleep_time*750); // 3/4 of the interval. Then poll. Also early enough for 60 Hz grids (33.3 / 66.7 ms)
        }
    }

    close(fd);

    return 0;
}
