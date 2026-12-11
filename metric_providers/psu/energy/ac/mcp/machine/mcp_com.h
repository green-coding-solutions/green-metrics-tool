#ifndef __MCP_COM_H
#define __MCP_COM_H

#include <stdbool.h>
#include <stdint.h>

enum mcp_types { f501, f511 };

int f511_init(const char *port);
/* Import-active energy counter in raw MCP units for channel 1 */
int f511_get_energy_ch1(uint64_t *ch1, int fd);
/* Line frequency in mHz */
int f511_get_line_frequency(uint16_t *line_frequency_mhz, int fd);
int f511_set_energy_counting(int fd, bool enable_energy);

#endif
