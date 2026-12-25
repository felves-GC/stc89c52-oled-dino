#ifndef __BUZZER_H__
#define __BUZZER_H__

/* Physical buzzer on the original 51-MS board.
 *
 * P11 jumper MUST be removed and the driver-side pin (pin 1, through R2 to
 * the Q7 S8050 base) MUST be driven only by P3.3.  P2.0/P2.1 stay exclusively
 * on the OLED I2C bus; this module never reads or writes P2.
 *
 * Timer0 stays the 1 ms game tick, Timer2 stays the mirrored OLED UART clock.
 * Timer1 runs in 8-bit auto-reload mode (mode 2) only while a tone is active.
 * Its ISR lives in main.c (SDCC emits this project's interrupt vector table
 * only in the module containing main), divides the hardware overflow rate
 * and toggles only P3.3.  Tone sequencing is non-blocking: main calls
 * buzzer_poll(ms_tick) on every pass.
 */

void buzzer_init(void);
void buzzer_stop(void);
void buzzer_score(unsigned char now);
void buzzer_death(unsigned char now);
void buzzer_victory(unsigned char now);
void buzzer_poll(unsigned char now);

/* Shared nibble counter for the Timer1 ISR in main.c.  Packed: high nibble = N
 * overflows per toggle, low nibble = remaining overflows. */
extern volatile unsigned char tone_div;

#endif
