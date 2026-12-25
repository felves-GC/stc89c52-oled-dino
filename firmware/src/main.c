/* 小恐龙 —— STC89C52RC + SSD1306 128x64 OLED（SDCC，精简版）
 * 引脚 P24：SDA=P2.0, SCL=P2.1, 写地址 0x78；P2.1 只作 OLED SCL
 * 提示音双路：本模块经 buzzer.c 用 Timer1 + P3.3 驱动板上蜂鸣器（硬件上
 * 必须拔掉 P11 跳帽并把驱动侧接到 P3.3）；同时仍经镜像 UART 上报轻量事件，
 * 供既有网页上位机选择发声。P2.0/P2.1 只留给 OLED I2C。
 * 语音上位机经镜像串口发单字节 'K' 时，作为一次虚拟 K1 新按下沿并入本循环，
 * 与物理 K1 共用同一套起跳/双击飞行判断；不占按键扫描状态、不存长按键。
 * 发 'C' 时视为虚拟按住 K2：与物理 K2 同样进入缩小，约 1 s 后自动松开。
 * 发 'A' 时视为一次虚拟 K4 点按：与物理 K4 同样翻转自动挡开关。
 * 发 'M' 时视为语音“手动”：直接把自动挡清零回手动（不是翻转，已手动时保持手动）。
 * 操作：K1=跳跃；K2=按住缩小成小恐龙（松开恢复）；K3=开始/重启（运行中按→重启并暂停，再按→开始）；
 *       K4=自动挡开关（以上均游戏开始后有效）
 * 障碍：仙人掌 page6(y48..55)、飞鸟 page5(y40..47)、地面断口 page7(y56..63，宽12列)，全部单页刷新
 * 天空：page0/page1 各一朵 16x7 云朵；x1=x0+48，x0∈[0,64]，屏内往复，任意时刻恰好两朵完整可见
 * 恐龙：正常 16px / 缩小 8px（自动挡遇飞鸟自动缩小）；站位固定 x=16
 * 显示：得分 page2-3(x100..115，16x16 大数字)；顶部 page0-1 留空统一颜色
 * 节拍：Timer0 1ms；25ms 逻辑拍；跳跃 25ms 一拍(52 拍有效≈1.3s，峰值 21px)
 * 按键：Timer0 每 1ms 采样 P1 高四位，按下稳定4ms/松开稳定8ms 消抖，事件位交主循环
 * 开机页：显示“第二组 / 12月24日”约2s后进入游戏画面（默认暂停，K3开始，K4开自动挡）
 * 一条命：撞到即结束（画面定格），K3 重启
 * 关卡：0～4分第一速度30px/s，5～9分第二速度40px/s，10～14分第三速度50px/s；
 *       越过第15个障碍即挑战成功，停止游戏并在OLED显示“挑战成功”，K3复位。
 */
#include <8052.h>
#include "oled.h"
#include "sprites.h"
#include "mirror.h"
#include "buzzer.h"

#define DINO_X           16
#define DINO_Y           40
#define SCORE_X         100
#define SCORE_Y          16
#define LOGIC_MS         25
#define JUMP_LEN         53
#define SPLASH_TICKS     80
#define SCORE_PER_SPEED   5
#define SPEED_BASE        3
#define SPEED_MAX         5
#define AUTO_JUMP_RANGE  12
#define AUTO_SHRINK_LEAD  3
#define AUTO_SHRINK_TRAIL 2
#define BUF_W            32
#define KEY_PRESS_MS      4
#define KEY_RELEASE_MS    8
#define SCORE_MAX        15
#define WIN_RENDER_PENDING 1u  /* logic_tick reached 15: victory frame not sent yet */
#define WIN_SCREEN_SHOWN   2u  /* victory frame already on OLED/mirror */
#define OVER_RENDER_PENDING 3u /* collision: GAME OVER frame not sent yet (game_over=1) */
#define OVER_SCREEN_SHOWN   4u /* GAME OVER frame already on OLED/mirror (game_over=1) */

/* Double-tap K1 flight (25 ms logic ticks). */
#define FLY_USES          3u
#define FLY_TAP_TICKS    12u   /* second K1 within ~300 ms after the first */
#define FLY_PASS_NEEDED   2u   /* carry two consecutive obstacles per activation */
#define FLY_CRUISE_H     24u   /* px above standing baseline; above every obstacle */
#define FLY_VSTEP         2u   /* 2 px per 25 ms tick = 80 px/s climb / dive */
#define FLY_LAND_H        4u   /* descend 24..6 then land from 4 in one tick */
#define FLY_BASE_Y       39u   /* sprite top-left anchor y when jump_h == 0 */
#define FLY_ANCHOR_X     -2    /* local body head aligns with normal dino at x16 */
#define FLY_RECT_H       20u   /* lit rows of a flight frame: local y1..20 */
#define FLY_SCREEN_X0     5    /* lit cols: local x7..31 shifted by anchor -2 */
#define FLY_PHASE_NONE    0u
#define FLY_PHASE_ASCEND  1u
#define FLY_PHASE_CRUISE  2u
#define FLY_PHASE_DESCEND 3u

/* Flow-light LEDs: only the six independent active-low LEDs D3..D8 on
 * P2.2..P2.7 are driven.  P2.0/P2.1 stay exclusively on the OLED I2C bus. */
#define LED_MODE_OFF      0u
#define LED_MODE_FLOW     1u
#define LED_MODE_DEAD     2u
#define LED_MODE_BLINK    3u
#define LED_BLINK_HALF_5MS 50u   /* 50 * 5 ms = 250 ms lit / 250 ms dark */
#define VK2_HOLD_TICKS     40u   /* voice K2 pulse: 40 * 25 ms = 1000 ms auto-release */

static unsigned char __idata pagebuf[BUF_W];
static unsigned char buf_x0, cur_page;
static volatile unsigned char ms_tick;
static volatile unsigned char __idata score;
static __bit game_over;
static __bit run_state;
static unsigned char __idata jumping, jump_idx, jump_h, dino_anim, jump_skip, auto_mode, small_auto, manual_small;
static int __idata cactus_x, prev_cactus_x;
static unsigned char __idata cactus_kind, cactus_speed, obstacle_type, lfsr, gap_wait;
static unsigned char __idata obstacle_scored;
static unsigned char __idata bird_anim, bird_cnt;
static int __idata cloud_x0, prev_cloud_x0;
static unsigned char __idata cloud_dir, cloud_lfsr;
static unsigned char __idata prev_dino_y, prev_dino_h, prev_dino_anim, prev_bird_anim;
static unsigned char __idata tick_no, obst_acc;
static volatile unsigned char keys_stable, keys_events, keys_raw, keys_cnt;
static unsigned char __idata crouch_left;   /* remaining logic ticks of a voice K2 pulse */
static unsigned char __idata score_dirty, clr_pending, clr_page, clr_x0, clr_x1;
static unsigned char __idata game_won;
/* Four hot LED variables use the remaining spare direct-RAM bytes 0x1c..0x1f,
 * keeping the combined LED+flight+buzzer firmware at >=80 bytes free for stack. */
static __data __at (0x1C) volatile unsigned char led_mode;
static __data __at (0x1D) volatile unsigned char led_period;
static __data __at (0x1E) volatile unsigned char led_sub;
static __data __at (0x1F) volatile unsigned char led_pos;
static volatile unsigned char led_elapsed;
/* Flight/buzzer state fills direct RAM 0x17..0x1f explicitly.  The linker
 * does not treat these __at bytes as occupied and will hand them to new
 * automatic variables: an early hardware build put audio_state/last at
 * 0x17/0x18 over the flight state (sprites mixed, jumps failed).  Do NOT add
 * automatic variables here without pinning them; use only bytes explicitly
 * freed below.  For the buzzer: tap_armed moved to a bit, fly_passed was
 * packed with flights_left, freeing 0x1A and 0x19 for audio_state/audio_last.
 * Stack starts at 0xaf with 81 bytes available. */
#define FLIGHTS_MASK     0x03u
#define FLY_PASSED_SHIFT 2u
#define FLY_PASSED_MASK  0x0Cu
#define FLIGHTS_GET()       ((unsigned char)(flight_pack & FLIGHTS_MASK))
#define FLIGHTS_SET(v)      do { flight_pack = (unsigned char)((flight_pack & (unsigned char)~FLIGHTS_MASK) | ((unsigned char)(v) & FLIGHTS_MASK)); } while (0)
#define FLY_PASSED_GET()    ((unsigned char)((flight_pack >> FLY_PASSED_SHIFT) & 0x03u))
#define FLY_PASSED_SET(v)   do { flight_pack = (unsigned char)((flight_pack & (unsigned char)~FLY_PASSED_MASK) | ((unsigned char)((unsigned char)(v) & 0x03u) << FLY_PASSED_SHIFT)); } while (0)
static __data __at (0x17) unsigned char flight_pack; /* flights_left bits0..1, fly_passed bits2..3 */
static __data __at (0x18) unsigned char fly_phase;
static __data __at (0x1B) unsigned char tap_tick;
static __bit tap_armed;
/* Timer1 audio nibble counter.  Declared here so the Timer1 ISR is compiled
 * in the module that owns the interrupt vector table; the linker places this
 * byte in DSEG direct RAM (0x29 in the verified build).  game_over/run_state
 * moved to bits so the stack keeps 81 bytes above the 80-byte guard line. */
volatile unsigned char tone_div;

/* 4-digit seven-segment score readout: P0 = active-high segment code,
 * P1 low nibble = digit select (bit0 rightmost).  The Timer0 ISR refreshes
 * one digit per 1 ms tick, deriving it directly from the live score so a
 * score change reaches the tube within one 4 ms scan cycle (before the OLED
 * repaint in the same main-loop pass).  P1 high nibble stays 0xF0 for keys. */
static unsigned char disp_pos;
static const __code unsigned char seg_code[10] = {0x3F,0x06,0x5B,0x4F,0x66,0x6D,0x7D,0x07,0x7F,0x6F};

/* Write a 6-bit "LED on" pattern to P2.2..P2.7 with individual bit
 * instructions (active-low outputs).  Never writes P2.0/P2.1 or the buzzer. */
#define LED_WRITE(on_mask) do { \
    unsigned char led_off_bits = (unsigned char)(((on_mask) & 0x3Fu) ^ 0x3Fu); \
    P2_2 = led_off_bits & 0x01u; \
    P2_3 = led_off_bits & 0x02u; \
    P2_4 = led_off_bits & 0x04u; \
    P2_5 = led_off_bits & 0x08u; \
    P2_6 = led_off_bits & 0x10u; \
    P2_7 = led_off_bits & 0x20u; \
} while (0)

static const __code unsigned char jump_tab[JUMP_LEN] = {
  0x06,0x06,0x07,0x07,0x08,0x08,0x09,0x09,0x0A,0x0A,0x0B,0x0B,0x0C,0x0C,0x0D,0x0D,0x0E,0x0E,0x0F,0x0F,0x10,0x10,0x11,0x11,
  0x12,0x12,0x13,0x13,0x14,0x14,0x15,0x15,0x14,0x13,0x12,0x11,0x10,0x0F,0x0E,0x0D,0x0C,0x0B,0x0A,0x09,0x08,0x07,0x06,0x05,
  0x04,0x03,0x02,0x01,0x00
};

/* Flow step period is stored in 5 ms units, fixed inside each score band. */
static unsigned char led_period_for_score(unsigned char s)
{
    if (s < 5) return 80u;      /* 400 ms: normal speed  0..4  */
    if (s < 10) return 60u;     /* 300 ms:               5..9  */
    return 44u;                 /* 220 ms: 第三档 10..14 */
}

/* Called from main context only.  Timer0 is masked while the shared state
 * and LED pins are switched atomically; the ISR then advances the pattern. */
static void led_set_mode(unsigned char mode)
{
    unsigned char saved_et0;
    saved_et0 = ET0;
    ET0 = 0;
    led_mode = mode;
    led_sub = 0;
    led_elapsed = 0;
    if (mode == LED_MODE_FLOW) {
        led_pos = 0;
        led_period = led_period_for_score((unsigned char)score);
        LED_WRITE(0x01u);               /* D3 first, then forward */
    } else if (mode == LED_MODE_DEAD) {
        LED_WRITE(0x3Fu);               /* D3..D8 all on, steady */
    } else if (mode == LED_MODE_BLINK) {
        led_pos = 1;                    /* start in the lit half */
        led_period = LED_BLINK_HALF_5MS;
        LED_WRITE(0x3Fu);               /* all on immediately */
    } else {
        LED_WRITE(0x00u);               /* all off */
    }
    ET0 = saved_et0;
}

static unsigned char small_now(void)
{
    return (unsigned char)(fly_phase == FLY_PHASE_NONE ? (small_auto | manual_small) : 0u);
}

/* 云朵专用 LFSR（与障碍 lfsr 独立） */
static unsigned char cloud_rand(void)
{
    if (cloud_lfsr & 1) cloud_lfsr = (unsigned char)((cloud_lfsr >> 1) ^ 0xB8);
    else cloud_lfsr >>= 1;
    if (cloud_lfsr == 0) cloud_lfsr = 0xA7;
    return cloud_lfsr;
}

void timer0_isr(void) __interrupt(1) __using(1)
{
    unsigned char raw, seg;
    /* Score is 0..15: show four zero-padded digits 0000..0015. */
    if (disp_pos == 0) seg = seg_code[score % 10];       /* rightmost: ones */
    else if (disp_pos == 1) seg = seg_code[score / 10]; /* tens */
    else seg = seg_code[0];                             /* two leading zeros */
    P1 = 0xF0;                                  /* all digit selects off */
    P0 = seg;                                   /* segment pattern */
    P1 = (unsigned char)(0xF0 | (1 << disp_pos)); /* enable one digit */
    disp_pos = (disp_pos + 1) & 0x03;
    TH0 = 0xFC; TL0 = 0x66; ms_tick++;
    raw = (unsigned char)(~(P1 >> 4) & 0x0F);
    if (raw != keys_raw) {
        keys_raw = raw; keys_cnt = 0;
    } else if (raw != keys_stable) {
        keys_cnt++;
        if (keys_cnt >= (unsigned char)((raw & (unsigned char)~keys_stable) ? KEY_PRESS_MS : KEY_RELEASE_MS)) {
            keys_events |= (unsigned char)(raw & (unsigned char)~keys_stable);
            keys_stable = raw;
            keys_cnt = 0;
        }
    } else keys_cnt = 0;

    /* LED effects advance on the same 1 ms tick; 5 ms resolution is plenty
     * for the 100..400 ms flow steps and the 250 ms blink halves. */
    if (led_mode == LED_MODE_FLOW || led_mode == LED_MODE_BLINK) {
        led_sub++;
        if (led_sub >= 5u) {
            led_sub = 0;
            led_elapsed++;
            if (led_elapsed >= led_period) {
                led_elapsed = 0;
                if (led_mode == LED_MODE_FLOW) {
                    led_pos++;
                    if (led_pos >= 6u) led_pos = 0;
                    LED_WRITE((unsigned char)(1u << led_pos));
                } else {
                    led_pos = (unsigned char)(led_pos ? 0u : 1u);
                    LED_WRITE(led_pos ? 0x3Fu : 0x00u);
                }
            }
        }
    }
}

/* Timer1 mode 2 overflow ISR: decrement the low-nibble prescaler; when it
 * expires reload it from the high nibble and toggle ONLY P3.3.  Both ISRs
 * use register bank 1 and the same default priority, so they cannot nest.
 * Hardware auto-reloads TH1 -> TL1; no 16-bit software reload is needed. */
void timer1_isr(void) __interrupt(3) __using(1)
{
    unsigned char d;
    d = tone_div;
    if ((d & 0x0Fu) > 1u) {
        tone_div = (unsigned char)(d - 1u);
    } else {
        tone_div = (unsigned char)((d & 0xF0u) | (d >> 4));
        P3_3 = !P3_3;
    }
}

/* 把精灵逐页合成到当前列窗口缓冲（y 不在页边界时按位拆到相邻两页）
 * 先按窗口/当前页裁剪：与本页或本窗口无关的精灵整段跳过，不再逐列空转 */
static void blit(int x, unsigned char y, unsigned char w, unsigned char pages, const __code unsigned char *spr)
{
    unsigned char sp, col, shift, p0, c0, c1, idx, sh, rgt, val;
    int xl, xr, win_l;
    const __code unsigned char *p;
    shift = y & 7;
    xl = x;
    xr = x + (int)w;
    win_l = (int)buf_x0;
    if (xr <= win_l || xl >= win_l + BUF_W) return;
    if (cur_page < (unsigned char)(y >> 3)) return;
    if (cur_page > (unsigned char)((y >> 3) + pages - 1 + (shift ? 1 : 0))) return;
    c0 = (xl < win_l) ? (unsigned char)(win_l - xl) : 0;
    c1 = (xr > win_l + BUF_W) ? (unsigned char)(win_l + BUF_W - xl) : w;
    for (sp = 0; sp < pages; sp++) {
        p0 = (unsigned char)((y >> 3) + sp);
        if (cur_page == p0) { rgt = 0; sh = shift; }
        else if (shift && cur_page == (unsigned char)(p0 + 1)) { rgt = 1; sh = (unsigned char)(8 - shift); }
        else continue;
        p = spr + (unsigned char)(sp * w) + c0;
        idx = (unsigned char)(xl + c0 - win_l);
        for (col = c0; col < c1; col++) {
            val = *p++;
            if (rgt) val >>= sh; else val <<= sh;
            pagebuf[idx++] |= val;
        }
    }
}

static unsigned char pix(const __code unsigned char *spr, unsigned char w, unsigned char col, unsigned char row)
{
    return (spr[(row >> 3) * w + col] >> (row & 7)) & 1;
}

/* 恐龙（缩小 8px / 正常 16px）与当前障碍物逐像素碰撞 */
static unsigned char collide(void)
{
    unsigned char small, dino_y, dino_h, oy, dx, dr, sx, sy, d_end, o_end;
    const __code unsigned char *dino;
    const __code unsigned char *obs;
    int ox;
    if (fly_phase != FLY_PHASE_NONE) return 0;   /* airborne flight clears every obstacle */
    if (obstacle_type == 2) {
        /* 地面断口：落地(jump_h==0)且水平重叠才撞；跳跃滞空即安全 */
        return (unsigned char)(jump_h == 0 && cactus_x <= DINO_X + DINO_WIDTH - 1 &&
                               cactus_x + OBS_W > DINO_X);
    }
    small = small_now();
    dino = small ? (dino_anim ? bmp_dino_small1 : bmp_dino_small0)
                 : (dino_anim ? bmp_dino1 : bmp_dino0);
    dino_y = (unsigned char)((small ? (DINO_Y + 8) : DINO_Y) - jump_h);
    dino_h = small ? 8 : 16;
    if (obstacle_type == 0) { obs = cactus_kind ? bmp_cactus2 : bmp_cactus1; oy = DINO_Y + 8; }
    else { obs = bird_anim ? bird_sprite1 : bird_sprite0; oy = DINO_Y; }
    ox = cactus_x;
    /* 包围盒粗判：水平或垂直不重叠直接判不碰（缩小恐龙对飞鸟即走此路） */
    if (ox >= DINO_X + DINO_WIDTH || ox + OBS_W <= DINO_X) return 0;
    d_end = (unsigned char)(dino_y + dino_h);
    o_end = (unsigned char)(oy + 8);
    if (d_end <= oy || dino_y >= o_end) return 0;
    for (dx = 0; dx < DINO_WIDTH; dx++) {
        sx = (unsigned char)(DINO_X + dx);
        if (sx < ox || sx >= ox + OBS_W) continue;
        for (dr = 0; dr < dino_h; dr++) {
            if (!pix(dino, DINO_WIDTH, dx, dr)) continue;
            sy = (unsigned char)(dino_y + dr);
            if (sy < oy || sy >= oy + 8) continue;
            if (pix(obs, OBS_W, (unsigned char)(sx - ox), (unsigned char)(sy - oy))) return 1;
        }
    }
    return 0;
}

static void buf_clear(void)
{
    unsigned char i;
    for (i = 0; i < BUF_W; i++) pagebuf[i] = 0;
}

/* 合成一页的 x0..x1 列段并写入 OLED */
static void render_block(unsigned char page, unsigned char bx, unsigned char x0, unsigned char x1)
{
    unsigned char small, i, px;
    int cx;
    cur_page = page; buf_x0 = bx; buf_clear();
    if (page < 2) {
        /* 天空页：page0/page1 各一朵云，另一朵位置 = cloud_x0 + 48（始终完整在屏内） */
        cx = (page == 0) ? cloud_x0 : (cloud_x0 + 48);
        blit(cx, (unsigned char)(page << 3), CLOUD_W, 1, cloud_sprite);
        oled_write_block(page, x0, (unsigned char)(x1 - x0 + 1), &pagebuf[x0 - bx]);
        return;
    }
    if (page == 7) {
        /* 地面页：用公式生成地面纹理，再把断口覆盖的列清零 */
        for (i = 0; i < BUF_W; i++) {
            px = (unsigned char)(bx + i);
            pagebuf[i] = (px & 3) ? 0x01 : 0x11;
        }
        if (obstacle_type == 2 && cactus_x < (int)bx + BUF_W && cactus_x + OBS_W > (int)bx) {
            for (i = 0; i < BUF_W; i++) {
                px = (unsigned char)(bx + i);
                if ((int)px >= cactus_x && (int)px < cactus_x + OBS_W) pagebuf[i] = 0;
            }
        }
        oled_write_block(page, x0, (unsigned char)(x1 - x0 + 1), &pagebuf[x0 - bx]);
        return;
    }
    blit(SCORE_X, SCORE_Y, 8, 2, &font16_num[(score / 10) * 16]);
    blit(SCORE_X + 8, SCORE_Y, 8, 2, &font16_num[(score % 10) * 16]);
    if (fly_phase != FLY_PHASE_NONE) {
        if (dino_anim == 0u)
            blit(FLY_ANCHOR_X, (unsigned char)(FLY_BASE_Y - jump_h), FLY_DINO_W, FLY_DINO_PAGES, bmp_dino_fly0);
        else if (dino_anim == 2u)
            blit(FLY_ANCHOR_X, (unsigned char)(FLY_BASE_Y - jump_h), FLY_DINO_W, FLY_DINO_PAGES, bmp_dino_fly2);
        else
            blit(FLY_ANCHOR_X, (unsigned char)(FLY_BASE_Y - jump_h), FLY_DINO_W, FLY_DINO_PAGES, bmp_dino_fly1);
    } else {
        small = small_now();
        if (small) blit(DINO_X, (unsigned char)(DINO_Y + 8 - jump_h), DINO_WIDTH, 1,
                        dino_anim ? bmp_dino_small1 : bmp_dino_small0);
        else blit(DINO_X, (unsigned char)(DINO_Y - jump_h), DINO_WIDTH, DINO_PAGES,
                  dino_anim ? bmp_dino1 : bmp_dino0);
    }
    if (cactus_x < 128 && cactus_x + OBS_W > 0) {
        if (obstacle_type == 0) blit(cactus_x, DINO_Y + 8, OBS_W, 1,
                                     cactus_kind ? bmp_cactus2 : bmp_cactus1);
        else if (obstacle_type == 1) blit(cactus_x, DINO_Y, OBS_W, 1, bird_anim ? bird_sprite1 : bird_sprite0);
    }
    oled_write_block(page, x0, (unsigned char)(x1 - x0 + 1), &pagebuf[x0 - bx]);
}

/* 重绘某页列区间 x0..x1：从 x0 起连续按 BUF_W 列分块（窄区间只写一次 I2C） */
static void render_region(unsigned char page, unsigned char x0, unsigned char x1)
{
    unsigned char bx, hi;
    bx = x0;
    while (bx <= x1) {
        hi = (unsigned char)(bx + BUF_W - 1);
        if (hi > x1) hi = x1;
        render_block(page, bx, bx, hi);
        if (hi == x1) break;
        bx = (unsigned char)(hi + 1);
    }
}

static void render_full(void)
{
    unsigned char page;
    for (page = 0; page < 8; page++) render_region(page, 0, 127);
    if (fly_phase != FLY_PHASE_NONE) {
        prev_dino_y = (unsigned char)(40u - jump_h);
        prev_dino_h = FLY_RECT_H;
    } else {
        prev_dino_y = (unsigned char)((small_now() ? (DINO_Y + 8) : DINO_Y) - jump_h);
        prev_dino_h = small_now() ? 8 : 16;
    }
    prev_cactus_x = cactus_x;
    prev_dino_anim = dino_anim;
    prev_bird_anim = bird_anim;
    prev_cloud_x0 = cloud_x0;
}

/* 云朵往复移动后的脏区重绘：两朵云一起动；page0 在 x0，page1 在 x0+48 */
static void render_clouds(void)
{
    int lo, hi;
    if (prev_cloud_x0 != cloud_x0) {
        lo = prev_cloud_x0 < cloud_x0 ? prev_cloud_x0 : cloud_x0;
        hi = (prev_cloud_x0 > cloud_x0 ? prev_cloud_x0 : cloud_x0) + CLOUD_W - 1;
        render_region(0, (unsigned char)lo, (unsigned char)hi);
        render_region(1, (unsigned char)(lo + 48), (unsigned char)(hi + 48));
        prev_cloud_x0 = cloud_x0;
    }
}

/* 只重绘恐龙与障碍物的脏区（按页合并去重）；障碍物：仙人掌 page6、飞鸟 page5 单页 */
static void render_dirty(void)
{
    unsigned char small, nh, ny, lo, hi, p, dpmin, dpmax, opmin, opmax, pmin, pmax, has_obs, has_d, has_o, prev_dx0;
    int dx0, dx1, ox0, ox1, lo2, hi2;
    if (fly_phase != FLY_PHASE_NONE) {
        nh = FLY_RECT_H;
        ny = (unsigned char)(40u - jump_h);
        dx0 = FLY_SCREEN_X0;
    } else {
        small = small_now(); nh = small ? 8 : 16;
        ny = (unsigned char)((small ? (DINO_Y + 8) : DINO_Y) - jump_h);
        dx0 = DINO_X;
    }
    lo = prev_dino_y < ny ? prev_dino_y : ny;
    hi = (unsigned char)(prev_dino_y + prev_dino_h - 1);
    if ((unsigned char)(ny + nh - 1) > hi) hi = (unsigned char)(ny + nh - 1);
    dpmin = lo >> 3; dpmax = hi >> 3;
    dx1 = DINO_X + DINO_WIDTH - 1;
    prev_dx0 = (unsigned char)((prev_dino_h == FLY_RECT_H) ? FLY_SCREEN_X0 : DINO_X);
    if (prev_dx0 < dx0) dx0 = prev_dx0;
    has_obs = 0; opmin = 0; opmax = 0; ox0 = 0; ox1 = 0;
    if (prev_cactus_x != cactus_x || (obstacle_type == 1 && prev_bird_anim != bird_anim)) {
        ox0 = prev_cactus_x < cactus_x ? prev_cactus_x : cactus_x;
        ox1 = (prev_cactus_x > cactus_x ? prev_cactus_x : cactus_x) + OBS_W - 1;
        if (ox0 < 0) ox0 = 0;
        if (ox1 > 127) ox1 = 127;
        if (ox0 <= ox1) {
            has_obs = 1;
            if (obstacle_type == 0) { opmin = 6; opmax = 6; }
            else if (obstacle_type == 1) { opmin = 5; opmax = 5; }
            else { opmin = 7; opmax = 7; }
        }
    }
    pmin = dpmin; pmax = dpmax;
    if (has_obs) {
        if (opmin < pmin) pmin = opmin;
        if (opmax > pmax) pmax = opmax;
    }
    for (p = pmin; p <= pmax; p++) {
        has_d = (unsigned char)(p >= dpmin && p <= dpmax);
        has_o = (unsigned char)(has_obs && p >= opmin && p <= opmax);
        if (has_d && has_o) {
            if (ox0 <= dx1 && ox1 >= dx0) {
                lo2 = dx0 < ox0 ? dx0 : ox0; hi2 = dx1 > ox1 ? dx1 : ox1;
                render_region(p, (unsigned char)lo2, (unsigned char)hi2);
            } else {
                render_region(p, (unsigned char)dx0, (unsigned char)dx1);
                render_region(p, (unsigned char)ox0, (unsigned char)ox1);
            }
        } else if (has_d) render_region(p, (unsigned char)dx0, (unsigned char)dx1);
        else if (has_o) render_region(p, (unsigned char)ox0, (unsigned char)ox1);
    }
    prev_dino_y = ny; prev_dino_h = nh; prev_cactus_x = cactus_x;
    prev_dino_anim = dino_anim;
    prev_bird_anim = bird_anim;
}

/* 随机选择下一个障碍（LFSR）：仙人掌 3/8、飞鸟 4/8、断口 1/8；断口保底
 * 规则不变。提高飞鸟权重后，考虑保底的实际长期比例约为仙人掌17%、
 * 飞鸟29%、断口55%（原版飞鸟仅约11%）。 */
static void spawn_obstacle(void)
{
    unsigned char k, old_page;
    int cx0, cx1;
    old_page = (obstacle_type == 0) ? 6 : (obstacle_type == 1 ? 5 : 7);
    cx0 = prev_cactus_x < cactus_x ? prev_cactus_x : cactus_x;
    cx1 = (prev_cactus_x > cactus_x ? prev_cactus_x : cactus_x) + OBS_W - 1;
    if (cx0 < 0) cx0 = 0;
    if (cx1 > 127) cx1 = 127;
    if (cx0 <= cx1) { clr_page = old_page; clr_x0 = (unsigned char)cx0; clr_x1 = (unsigned char)cx1; clr_pending = 1; }
    if (lfsr & 1) lfsr = (unsigned char)((lfsr >> 1) ^ 0xB8); else lfsr >>= 1;
    if (lfsr == 0) lfsr = 0xA7;
    k = (unsigned char)(lfsr & 0x07);
    obstacle_type = (k < 3) ? 0 : (k < 7 ? 1 : 2);
    if (obstacle_type != 2) {
        if (++gap_wait >= 2) { obstacle_type = 2; gap_wait = 0; }   /* 保底：最多连续2个非断口后必出断口 */
    } else gap_wait = 0;
    cactus_kind = (unsigned char)((lfsr >> 3) & 0x01);
    cactus_x = 128 + ((int)((lfsr >> 4) & 0x07));
    cactus_speed = SPEED_BASE + score / SCORE_PER_SPEED;
    if (cactus_speed > SPEED_MAX) cactus_speed = SPEED_MAX;
    obst_acc = 0; small_auto = 0;
    prev_cactus_x = cactus_x;
    bird_anim = 0; bird_cnt = 0; prev_bird_anim = 0;
    obstacle_scored = 0;
}

static void reset_game(void)
{
    buzzer_stop();
    run_state = 0;
    score = 0; game_over = 0; game_won = 0; jumping = 0; jump_idx = 0; jump_h = 0; dino_anim = 0;
    fly_phase = FLY_PHASE_NONE; flight_pack = 0; FLIGHTS_SET(FLY_USES); tap_armed = 0; tap_tick = 0;
    jump_skip = 0; auto_mode = 0; small_auto = 0; manual_small = 0; crouch_left = 0;
    cactus_x = 128; cactus_kind = 0; cactus_speed = SPEED_BASE; obstacle_type = 0;
    lfsr = (unsigned char)(ms_tick ? ms_tick : 0xA7); tick_no = 0;
    obst_acc = 0; score_dirty = 0;
    gap_wait = 0;
    obstacle_scored = 0;
    bird_anim = 0; bird_cnt = 0; prev_bird_anim = 0;
    cloud_lfsr = (unsigned char)(ms_tick ^ 0x5A);
    if (cloud_lfsr == 0) cloud_lfsr = 0xC3;
    cloud_x0 = (int)(cloud_rand() & 0x3F);          /* 0..63，保持 x1=x0+48 ≤111 */
        cloud_dir = (unsigned char)(cloud_rand() & 0x01);
        prev_cloud_x0 = cloud_x0;
    led_set_mode(LED_MODE_OFF);
}

/* 立即起跳：按下并消抖确认后直接抬到 jump_tab[0]，由主循环当场渲染（不等下一个 25ms 拍）。
 * hold_first=1：本轮跳跃的首个逻辑拍只清标志不推进（手动按键在拍间起跳，保持原落点）；
 * hold_first=0：在逻辑拍内起跳（自动挡），下一拍直接推进。 */
static void start_jump(unsigned char hold_first)
{
    jumping = 1; jump_idx = 0; jump_h = jump_tab[0]; jump_skip = hold_first;
}

/* 推进跳跃（25ms 一拍、52 拍有效≈1.3s，峰值 21px；表末位 0 仅占位） */
static void advance_jump(void)
{
    if (!jumping) return;
    if (jump_skip) { jump_skip = 0; return; }
    jump_idx++;
    if (jump_idx >= JUMP_LEN - 1) { jumping = 0; jump_h = 0; jump_idx = 0; tap_armed = 0; }
    else jump_h = jump_tab[jump_idx];
}

/* Flight vertical model, called once per 25 ms logic tick while airborne.
 * ASCEND: +2 px/tick from the current jump height until 24 px cruise.
 * CRUISE: held until the second obstacle has been passed (handled in logic_tick).
 * DESCEND: -2 px/tick; once <=4 px, touch down to 0 in this tick and restore
 * normal running sprite/state.  Every flying tick is at height >=6, keeping
 * the 36x22 sprite inside OLED pages 2..6 (no ground-page overlap). */
static void advance_flight(void)
{
    if (fly_phase == FLY_PHASE_ASCEND) {
        jump_h = (unsigned char)(jump_h + FLY_VSTEP);
        if (jump_h >= FLY_CRUISE_H) {
            jump_h = FLY_CRUISE_H;
            fly_phase = FLY_PHASE_CRUISE;
        }
    } else if (fly_phase == FLY_PHASE_DESCEND) {
        if (jump_h <= FLY_LAND_H) {
            jump_h = 0;
            fly_phase = FLY_PHASE_NONE;
            FLY_PASSED_SET(0);
            dino_anim = 0;
        } else {
            jump_h = (unsigned char)(jump_h - FLY_VSTEP);
        }
    }
}

/* 每 25ms 一次：动画、自动应对、障碍、碰撞 */
static void logic_tick(void)
{
    tick_no++;
    if (crouch_left) crouch_left--;   /* voice K2 pulse expires by itself, even if the PC is gone */
    if (fly_phase != FLY_PHASE_NONE) {
        dino_anim = (unsigned char)((tick_no >> 1) & 3u);   /* U,D,U,D wing + leg cycle */
    } else if ((tick_no & 3) == 0) dino_anim ^= 1;
    if (obstacle_type == 1 && cactus_x < 128 && cactus_x + OBS_W > 0) {
        if (++bird_cnt >= 3) { bird_cnt = 0; bird_anim ^= 1; }   /* 每3拍(75ms)扇一次翅膀 */
    } else bird_cnt = 0;
    if ((tick_no & 7) == 0) {                                    /* 每8拍(200ms)两朵云一起往复1px */
        if (cloud_dir) {
            cloud_x0++;
            if (cloud_x0 >= 64) { cloud_x0 = 64; cloud_dir = 0; }
        } else {
            cloud_x0--;
            if (cloud_x0 <= 0) { cloud_x0 = 0; cloud_dir = 1; }
        }
    }
    if (fly_phase != FLY_PHASE_NONE) {
        small_auto = 0;                     /* auto-player pauses during flight */
        advance_flight();
    } else {
        advance_jump();
        if (auto_mode) {
            if (obstacle_type != 1) {      /* 仙人掌/地面断口：到跟前自动起跳 */
                small_auto = 0;
                if (!jumping && cactus_x > DINO_X &&
                    cactus_x <= DINO_X + DINO_WIDTH - 1 + AUTO_JUMP_RANGE) start_jump(0);
            } else {                        /* 飞鸟：接近时自动缩小钻过 */
                small_auto = (cactus_x <= DINO_X + DINO_WIDTH + AUTO_SHRINK_LEAD &&
                              cactus_x + OBS_W > DINO_X - AUTO_SHRINK_TRAIL) ? 1 : 0;
            }
        } else small_auto = 0;
    }
    obst_acc += cactus_speed;
    while (obst_acc >= 4) { obst_acc -= 4; cactus_x--; }
    /* Score as soon as the obstacle's trailing edge has fully crossed the
     * dinosaur (no overlap with its x16..29 body), not after it exits the
     * left screen edge.  Spawning still happens only off-screen below, so
     * obstacle timing/distribution is unchanged; each obstacle scores once. */
    if (!obstacle_scored && cactus_x + OBS_W <= DINO_X) {
        obstacle_scored = 1;
        if (fly_phase != FLY_PHASE_NONE && FLY_PASSED_GET() < FLY_PASS_NEEDED) {
            FLY_PASSED_SET((unsigned char)(FLY_PASSED_GET() + 1u));
            if (FLY_PASSED_GET() >= FLY_PASS_NEEDED) {
                FLY_PASSED_SET(FLY_PASS_NEEDED);
                fly_phase = FLY_PHASE_DESCEND;   /* carried two obstacles: glide down */
            }
        }
        if (score < SCORE_MAX) {
            score++;
            score_dirty = 1;
            /* Keep the PC event protocol unchanged.  Onboard buzzer: normal
             * points keep the short C7 chime; point 15 replaces it with the
             * original rising victory fanfare, then main shows the win screen. */
            mirror_send_event(MIRROR_EV_SCORE);
            if (score >= SCORE_MAX) {
                /* Full score: freeze the current frame as-is (the just-passed
                 * obstacle stays where it is) and blink D3..D8 until K3. */
                buzzer_victory(ms_tick);
                game_won = WIN_RENDER_PENDING;
                run_state = 0;
                led_set_mode(LED_MODE_BLINK);
                return;
            }
            buzzer_score(ms_tick);
            led_period = led_period_for_score((unsigned char)score);
        }
    }
    if (cactus_x + OBS_W <= 0) {
        spawn_obstacle();
    }
    if (collide()) {
        game_over = 1;
        game_won = OVER_RENDER_PENDING;   /* game_won byte also carries end-screen state */
        run_state = 0;
        led_set_mode(LED_MODE_DEAD);
        mirror_send_event(MIRROR_EV_DEATH);
        buzzer_death(ms_tick);
    }
}

/* 挑战成功页：整屏黑底，四字“挑战成功”以16x16黑体从x=32、y=24起每格16px
 * 排开（font_victory连续4格）。仍经oled_write_block同步真OLED与只读镜像。 */
static void render_victory(void)
{
    unsigned char page, bx, i;
    for (page = 0; page < 8; page++) {
        for (bx = 0; bx < 128; bx += BUF_W) {
            cur_page = page; buf_x0 = bx; buf_clear();
            for (i = 0; i < 4; i++)
                blit((int)(32u + (i << 4)), 24, 16, 2, &font_victory[(unsigned char)(i << 5)]);
            oled_write_block(page, bx, BUF_W, pagebuf);
            buzzer_poll(ms_tick);
        }
    }
}

/* 死亡提示页：同风格整屏黑底白字“GAME OVER”。9个固定8x16格（含空格）
 * 从x=28、y=24起每格8px排开（font_gameover连续9格）。每块后轮询音序，
 * 让死亡双响+BGM按拍完整播放；真OLED与只读镜像同步。 */
static void render_gameover(void)
{
    unsigned char page, bx, i;
    for (page = 0; page < 8; page++) {
        for (bx = 0; bx < 128; bx += BUF_W) {
            cur_page = page; buf_x0 = bx; buf_clear();
            for (i = 0; i < 9; i++)
                blit((int)(28u + (i << 3)), 24, 8, 2, &font_gameover[(unsigned char)(i << 4)]);
            oled_write_block(page, bx, BUF_W, pagebuf);
            buzzer_poll(ms_tick);
        }
    }
}

/* 开机页：显示“第二组 / 12月24日”（全部在 y>=16），停留约 2s 后进入游戏画面。
 * 上行3个16x16字宽48px，从x=40起（x40/56/72）水平居中；下行6格
 * “12月24日”宽64px，保持原x=32..95居中、原字号与原停留时长不变。 */
static void show_splash(void)
{
    unsigned char page, bx, last, n;
    for (page = 0; page < 8; page++) {
        for (bx = 0; bx < 128; bx += BUF_W) {
            cur_page = page; buf_x0 = bx; buf_clear();
            blit(40, 16, 16, 2, hz_di);
            blit(56, 16, 16, 2, hz_er);
            blit(72, 16, 16, 2, hz_zu);
            blit(32, 40, 8, 2, &font16_num[1 * 16]);
            blit(40, 40, 8, 2, &font16_num[2 * 16]);
            blit(48, 40, 16, 2, hz_yue);
            blit(64, 40, 8, 2, &font16_num[2 * 16]);
            blit(72, 40, 8, 2, &font16_num[4 * 16]);
            blit(80, 40, 16, 2, hz_ri);
            oled_write_block(page, bx, BUF_W, pagebuf);
        }
    }
    oled_on();
    last = ms_tick;
    for (n = 0; n < SPLASH_TICKS; ) {
        if ((unsigned char)(ms_tick - last) >= LOGIC_MS) { last += LOGIC_MS; n++; }
    }
}

void main(void)
{
    unsigned char edge, dirty, full, last_tick, sn, ny, nh, req;
    P0 = 0x00; P1 = 0xF0; P2 = 0xFF;
    disp_pos = 0;
    keys_stable = 0; keys_events = 0; keys_raw = 0; keys_cnt = 0;
    /* Timer0 mode 1 (1 ms game tick); Timer1 mode 2 (8-bit auto-reload audio).
     * Explicitly setting both nibbles avoids the old 13-bit Timer1 bug. */
    TMOD = 0x21;
    buzzer_init();
    TH0 = 0xFC; TL0 = 0x66; ET0 = 1; EA = 1; TR0 = 1;
    mirror_init();
    oled_init(); show_splash();
    reset_game(); render_full();
    ET0 = 0; keys_events = 0; ET0 = 1;
    last_tick = ms_tick;
    while (1) {
        buzzer_poll(ms_tick);
        dirty = 0; full = 0;
        req = mirror_take_request();
        if (req == MIRROR_REQ_FULL) full = 1;
        ET0 = 0; edge = keys_events; keys_events = 0; ET0 = 1;
        if (req == MIRROR_REQ_K1) edge |= 0x01;   /* virtual K1 behaves as a physical new press */
        if (edge & 0x04) {
            if (run_state || game_over || game_won) {
                reset_game(); full = 1; last_tick = ms_tick;
            } else {
                run_state = 1; last_tick = ms_tick;
                led_set_mode(LED_MODE_FLOW);
            }
        }
        if (((edge & 0x08) || req == MIRROR_REQ_K4) && run_state) auto_mode ^= 1;   /* 物理 K4 或语音"无敌"翻转自动挡 */
        if (req == MIRROR_REQ_MANUAL && run_state) auto_mode = 0;                    /* 语音"手动"：明确切回手动挡 */
        if ((edge & 0x01) && run_state) {
            if (fly_phase != FLY_PHASE_NONE) {
                /* K1 is ignored while already flying / descending. */
            } else if (jumping) {
                /* Second distinct K1 press inside the window: start flight. */
                if (tap_armed && FLIGHTS_GET() &&
                    (unsigned char)(tick_no - tap_tick) <= FLY_TAP_TICKS) {
                    tap_armed = 0;
                    FLIGHTS_SET((unsigned char)(FLIGHTS_GET() - 1u));
                    FLY_PASSED_SET(0);
                    fly_phase = FLY_PHASE_ASCEND;
                    jumping = 0; jump_idx = 0; jump_skip = 0; small_auto = 0;
                    dino_anim = (unsigned char)((tick_no >> 1) & 3u);
                }
            } else {
                start_jump(1);
                tap_armed = 1;
                tap_tick = tick_no;
            }
        }
        if (req == MIRROR_REQ_K2 && run_state) crouch_left = VK2_HOLD_TICKS;   /* voice "蹲/吨/吞": virtual K2 hold */
        if (run_state) manual_small = (unsigned char)(((keys_stable & 0x02) || crouch_left) ? 1 : 0);   /* 物理或虚拟 K2 按住缩小 */
        if (run_state) {
            if ((unsigned char)(ms_tick - last_tick) >= LOGIC_MS) {
                last_tick += LOGIC_MS; logic_tick();
            }
            if ((unsigned char)(ms_tick - last_tick) >= LOGIC_MS) last_tick = ms_tick;
        } else last_tick = ms_tick;
        if (game_won) {
            if (game_won == WIN_RENDER_PENDING || game_won == OVER_RENDER_PENDING || full) {
                if (game_over) {
                    game_won = OVER_SCREEN_SHOWN;
                    render_gameover();
                } else {
                    game_won = WIN_SCREEN_SHOWN;
                    render_victory();
                }
                score_dirty = 0;
                clr_pending = 0;
            }
            last_tick = ms_tick;
            continue;                 /* keep end screen until K3 resets to READY */
        }
        if (fly_phase != FLY_PHASE_NONE) {
            ny = (unsigned char)(40u - jump_h);
            nh = FLY_RECT_H;
        } else {
            sn = small_now();
            ny = (unsigned char)((sn ? (DINO_Y + 8) : DINO_Y) - jump_h);
            nh = sn ? 8 : 16;
        }
        if (ny != prev_dino_y || nh != prev_dino_h || dino_anim != prev_dino_anim ||
            cactus_x != prev_cactus_x || (obstacle_type == 1 && bird_anim != prev_bird_anim)) dirty = 1;
        if (full) {
            render_full(); last_tick = ms_tick; clr_pending = 0; score_dirty = 0;
        } else {
            if (dirty) render_dirty();
            if (clr_pending) { clr_pending = 0; render_region(clr_page, clr_x0, clr_x1); }
            if (score_dirty) {
                score_dirty = 0;
                render_region(2, SCORE_X, SCORE_X + 15);
                render_region(3, SCORE_X, SCORE_X + 15);
            }
            render_clouds();
        }
    }
}
