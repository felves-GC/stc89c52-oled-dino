/* Physical passive-buzzer tone generator and non-blocking score/death cues.
 *
 * Hardware path: P3.3 -> P11 pin1 -> R2 1k -> Q7 S8050 base; Q7 sinks BZ1 to
 * GND.  P11 pin2/P2.1 and the whole P2 bus are never touched here.  Idle and
 * silence gaps hold P3.3 low (Q7 off).
 *
 * Timer1 mode 2: f_overflow = 921600 / C, C = 256 - TH1 (11.0592 MHz, 12T).
 * The ISR toggles P3.3 once per N overflows, so f_tone = 460800 / (N * C).
 * N and the down-counter share one byte: high nibble = N, low nibble = count.
 * This gives hardware auto-reload without a 16-bit software reload shadow and
 * keeps the ISR short.  Resulting pitches are within 0.26% of the targets.
 * The ISR itself is in main.c next to timer0_isr so the project's single
 * SDCC-generated interrupt vector table includes both vectors.
 */
#include <8052.h>
#include "buzzer.h"

typedef struct {
    unsigned char reload;  /* TH1/TL1 initial value: C = 256 - reload */
    unsigned char div;     /* overflows per P3.3 toggle, 1..9 */
    unsigned char on_ms;   /* tone duration, 1..250 ms */
    unsigned char gap_ms;  /* silent gap after this note, 0..100 ms */
} note_t;

/* index 0: score C7; indices 1..8: death D4, A3, E6, E6, D6, C6, B5, A5;
 * indices 9..14: original victory fanfare C6, E6, G6, C7, G6, C7.
 * Durations/gaps (ms): 70/20, 70/20, 70/20, 140/20, 80/20, 250/0. */
static const __code note_t tune[15] = {
    { 0x24u, 1u,  35u,   0u },
    { 0x20u, 7u, 200u,  80u },
    { 0x17u, 9u, 250u, 100u },
    { 0x51u, 2u, 100u,  20u },
    { 0x51u, 2u, 100u,  20u },
    { 0x3Cu, 2u, 110u,  20u },
    { 0x24u, 2u, 120u,  20u },
    { 0x17u, 2u, 130u,  20u },
    { 0x51u, 3u, 240u,   0u },
    { 0x24u, 2u,  70u,  20u },   /* C6 1047.27 Hz */
    { 0x51u, 2u,  70u,  20u },   /* E6 1316.57 Hz */
    { 0x6Du, 2u,  70u,  20u },   /* G6 1567.35 Hz (new only for victory) */
    { 0x24u, 1u, 140u,  20u },   /* C7 2094.55 Hz */
    { 0x6Du, 2u,  80u,  20u },   /* G6 */
    { 0x24u, 1u, 250u,   0u }    /* C7 final held tone */
};

#define AUD_IDLE       0u
#define AUD_TONE_FIRST 1u   /* 1..15: tone of tune[state-1] */
#define AUD_GAP_FIRST 16u   /* 16..30: gap of tune[state-16] */

/* These two main-context bytes are pinned explicitly in direct RAM.  SDCC's
 * linker does not see main.c's absolute __data flight bytes as occupied and
 * puts new automatic variables in the low gap: the first hardware build
 * landed audio_state/audio_last at 0x17/0x18 over flight state (sprites mixed,
 * jumps failed).  Trying to pin at 0xAD/0xAE was also wrong because the auto
 * ISEG already ended there.  The safe bytes are ones explicitly freed in
 * main.c's absolute block: 0x1A (tap_armed moved to a bit) holds audio_state;
 * 0x19 (fly_passed packed into flight_pack at 0x17) holds audio_last.
 * Byte map: 17 flight_pack, 18 fly_phase, 19 audio_last, 1A audio_state,
 * 1B tap_tick, 1C..1F LED state.  Linker-owned DSEG begins at 0x21 and
 * stack at 0xaf..0xff (81 bytes). */
static __data __at (0x1A) unsigned char audio_state;
static __data __at (0x19) unsigned char audio_last;

static void tone_stop(void)
{
    TR1 = 0;
    ET1 = 0;
    P3_3 = 0;             /* NPN off: silent with no DC through BZ1 */
}

static void tone_start(unsigned char idx)
{
    unsigned char r, d;
    TR1 = 0;
    ET1 = 0;
    P3_3 = 0;
    r = tune[idx].reload;
    d = tune[idx].div;
    TH1 = r;              /* mode 2 reload and initial counter */
    TL1 = r;
    tone_div = (unsigned char)((unsigned char)(d << 4) | d);
    TF1 = 0;
    ET1 = 1;
    TR1 = 1;
}

void buzzer_init(void)
{
    TR1 = 0;
    ET1 = 0;
    TF1 = 0;
    P3_3 = 0;             /* early idle-low; P11 jumper must be physically off */
    TH1 = 0;
    TL1 = 0;
    tone_div = 0;
    audio_state = AUD_IDLE;
    audio_last = 0;
}

void buzzer_stop(void)
{
    tone_stop();
    audio_state = AUD_IDLE;
}

void buzzer_score(unsigned char now)
{
    tone_start(0u);
    audio_last = now;
    audio_state = AUD_TONE_FIRST;        /* tune[0], C7 ~2094.5 Hz for 35 ms */
}

void buzzer_death(unsigned char now)
{
    tone_start(1u);                      /* D4 first; overrides any score tone */
    audio_last = now;
    audio_state = (unsigned char)(AUD_TONE_FIRST + 1u);
}

void buzzer_victory(unsigned char now)
{
    tone_start(9u);                      /* first note of the C-major fanfare */
    audio_last = now;
    audio_state = (unsigned char)(AUD_TONE_FIRST + 9u);
}

/* Call from the main loop only.  Durations use Timer0's 1 ms tick, so a slow
 * OLED/mirror pass never stops the timer-generated tone; the next poll simply
 * advances the sequence.  No blocking wait anywhere in this module. */
void buzzer_poll(unsigned char now)
{
    const __code note_t *n;
    unsigned char s, idx;

    s = audio_state;
    if (s == AUD_IDLE) return;
    if (s < AUD_GAP_FIRST) {
        idx = (unsigned char)(s - AUD_TONE_FIRST);
        n = &tune[idx];
        if ((unsigned char)(now - audio_last) < n->on_ms) return;
        tone_stop();
        if (n->gap_ms != 0u) {
            audio_last = (unsigned char)(audio_last + n->on_ms);
            audio_state = (unsigned char)(s + 15u);
        } else {
            audio_state = AUD_IDLE;
        }
    } else {
        idx = (unsigned char)(s - AUD_GAP_FIRST);
        n = &tune[idx];
        if ((unsigned char)(now - audio_last) < n->gap_ms) return;
        audio_last = (unsigned char)(audio_last + n->gap_ms);
        audio_state = (unsigned char)(s - 14u);  /* next tone state */
        tone_start((unsigned char)(idx + 1u));
    }
}
