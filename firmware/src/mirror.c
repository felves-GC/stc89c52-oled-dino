/* OLED-to-PC mirror transport (TX polling only; no UART interrupt is enabled).
 *
 * Packet format (all multi-byte fields are one byte):
 *   block:   A5 5A 01 page col len data[len] xor
 *   display: A5 5A 02 on                            xor
 *   event:   A5 5A 03 code                          xor
 * xor covers the command/fields/data after the two sync bytes.
 * A block replaces GDDRAM page "page", columns col..col+len-1, LSB = top row.
 * An event is a lightweight game notification for the PC-hosted sound effects;
 * it never touches any GPIO, timer or interrupt.  The PC accepts event frames
 * without repainting the OLED shadow.
 * The PC bridge sends 'R' when it needs a fresh full-screen snapshot; main
 * answers at its next loop by setting its existing "full" repaint flag.
 * It sends 'K' for one virtual K1 tap from the voice-control bridge; main
 * merges that into its existing K1 new-press edge.  It may also send 'C' for
 * a virtual K2 crouch pulse; main holds its existing small mode for ~1 s then
 * auto-releases.  It may also send 'A' for a virtual K4 tap, merged into the
 * existing auto_mode toggle, or 'M' to force manual mode (auto_mode = 0).
 * RX stays polled; unknown bytes are ignored.
 */
#include <8052.h>
#include "mirror.h"

#define MIRROR_SYNC0      0xA5u
#define MIRROR_SYNC1      0x5Au
#define MIRROR_CMD_BLOCK  0x01u
#define MIRROR_CMD_DISPLAY 0x02u
#define MIRROR_CMD_EVENT  0x03u

static void mirror_tx(unsigned char c)
{
    SBUF = c;
    while (!TI) {
    }
    TI = 0;
}

void mirror_init(void)
{
    ES = 0;                 /* polling only; Timer0 keeps EA=1 */
    PCON &= 0x7F;           /* SMOD = 0 */
    SCON = 0x50;            /* mode 1, 8-bit UART, REN = 1 */
    TI = 0;
    RI = 0;
    T2CON = 0x34;           /* RCLK=TCLK=1, TR2=1: Timer2 baud generator */
    RCAP2H = 0xFF;          /* 65536 - 3 = 0xFFFD -> 115200 @ 11.0592 MHz */
    RCAP2L = 0xFD;
    TH2 = 0xFF;
    TL2 = 0xFD;
    mirror_set_display(0x00u);  /* display OFF while boot/splash GRAM is loading */
}

void mirror_set_display(unsigned char on)
{
    unsigned char sum;
    sum = (unsigned char)(MIRROR_CMD_DISPLAY ^ on);
    mirror_tx(MIRROR_SYNC0);
    mirror_tx(MIRROR_SYNC1);
    mirror_tx(MIRROR_CMD_DISPLAY);
    mirror_tx(on);
    mirror_tx(sum);
}

/* PC-hosted buzzer events: five bytes, sent from main context only.  Returns
 * after the UART has accepted the final byte (TI polling), about 0.43 ms at
 * 115200 bit/s; Timer0 keeps running throughout. */
void mirror_send_event(unsigned char code)
{
    unsigned char sum;
    sum = (unsigned char)(MIRROR_CMD_EVENT ^ code);
    mirror_tx(MIRROR_SYNC0);
    mirror_tx(MIRROR_SYNC1);
    mirror_tx(MIRROR_CMD_EVENT);
    mirror_tx(code);
    mirror_tx(sum);
}

void mirror_send_block(unsigned char page, unsigned char col, unsigned char len, unsigned char __idata *buf)
{
    unsigned char i, sum, value;
    if (len == 0u) return;
    sum = (unsigned char)(MIRROR_CMD_BLOCK ^ page ^ col ^ len);
    mirror_tx(MIRROR_SYNC0);
    mirror_tx(MIRROR_SYNC1);
    mirror_tx(MIRROR_CMD_BLOCK);
    mirror_tx(page);
    mirror_tx(col);
    mirror_tx(len);
    for (i = 0; i < len; i++) {
        value = buf[i];
        sum ^= value;
        /* Inline the hot data path: one idata read and one UART write/byte. */
        SBUF = value;
        while (!TI) {
        }
        TI = 0;
    }
    mirror_tx(sum);
}

unsigned char mirror_take_request(void)
{
    if (!RI) return 0;
    RI = 0;
    return SBUF;
}
