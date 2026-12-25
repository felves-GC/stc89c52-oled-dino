#ifndef __MIRROR_H__
#define __MIRROR_H__

/* One-way OLED mirror transport: STC89C52RC TX -> CH340 -> PC web page.
 * UART mode 1 (8N1), Timer2 baud generator, 115200 bit/s at 11.0592 MHz.
 * PC -> MCU (single byte, polled in main context):
 *   'R' (0x52) asks main to repaint and resend all pages;
 *   'K' (0x4B) is a virtual K1 new-press edge (voice control tap);
 *   'C' (0x43) is a virtual K2 crouch pulse (voice control, ~1 s auto-release).
 *   'A' (0x41) is a virtual K4 tap (voice control, toggles auto_mode like K4).
 *   'M' (0x4D) is a virtual MANUAL command (voice control, forces auto_mode off).
 * The same TX stream also carries tiny game-event frames for the PC-hosted
 * Web Audio sound effects: A5 5A 03 code xor.  No MCU pin drives a sounder.
 */
#define MIRROR_EV_SCORE 0x01u   /* one obstacle passed (also the 15-point final chime) */
#define MIRROR_EV_DEATH 0x02u   /* collision: low double hit + failure BGM */
#define MIRROR_REQ_FULL 0x52u   /* 'R' */
#define MIRROR_REQ_K1   0x4Bu   /* 'K' */
#define MIRROR_REQ_K2   0x43u   /* 'C' */
#define MIRROR_REQ_K4   0x41u   /* 'A' */
#define MIRROR_REQ_MANUAL 0x4Du /* 'M' */

void mirror_init(void);
void mirror_send_block(unsigned char page, unsigned char col, unsigned char len, unsigned char __idata *buf);
void mirror_set_display(unsigned char on);
void mirror_send_event(unsigned char code);
unsigned char mirror_take_request(void);   /* received byte, or 0 if none (main checks known requests) */

#endif
