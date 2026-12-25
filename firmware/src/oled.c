/* SSD1306 128x64 OLED 驱动（SDCC，精简快速版）
 * 板载 P24 接口：SDA=P2.0（位地址 0xA0），SCL=P2.1（位地址 0xA1），I2C 写地址 0x78
 * 原装板 P11 跳线把 P2.1 与蜂鸣器驱动侧相连；实物蜂鸣器重做后必须拔掉
 * P11 跳帽并把驱动侧改接独立 P3.3。本项目始终让 P2.0/P2.1 只作 OLED I2C。
 *
 * 时序优化（2026-12-18）：
 *  - 延时不再调用函数，直接内联 nop；电平切换用 8051 位指令（SETB/CLR/MOV bit,C），
 *    不再对 P2 做整字节读改写；每 bit 由约 36 周期降到约 8–9 周期（SCL≈100–115 kHz）
 *  - i2c_write_byte 用内联汇编：rlc a 把最高位送进 C，再 mov P2.0,C
 *  - r6 在写字节入口/出口 push/pop，保护调用方可能存活在该寄存器里的值
 */
#include <8052.h>
#include "oled.h"
#include "mirror.h"

#define OLED_ADDR 0x78

/* SDA=P2.0，SCL=P2.1：位地址 0xA0/0xA1 */
static void i2c_start(void) __naked
{
    __asm
        setb 0xa0       ; SDA=1
        setb 0xa1       ; SCL=1
        nop
        nop
        nop
        nop
        nop             ; tSU;STA
        clr 0xa0        ; SDA 1->0 while SCL=1：START
        nop
        nop
        nop
        nop             ; tHD;STA
        clr 0xa1        ; SCL=0
        nop
        ret
    __endasm;
}

static void i2c_stop(void) __naked
{
    __asm
        clr 0xa0        ; SDA=0
        setb 0xa1       ; SCL=1
        nop
        nop
        nop
        nop             ; tSU;STO
        setb 0xa0       ; SDA 0->1 while SCL=1：STOP
        nop
        nop
        ret
    __endasm;
}

/* 发送 1 字节（MSB first）；第 9 个时钟释放 SDA 收 ACK（忽略 ACK 电平） */
static void i2c_write_byte(unsigned char dat) __naked
{
    dat;
    __asm
        push 0x06
        mov a, dpl
        mov r6, #0x08
        clr c
    i2c_wb_bit:
        rlc a           ; 最高位进 C
        mov 0xa0, c     ; SDA = C
        setb 0xa1       ; SCL=1
        nop
        clr 0xa1        ; SCL=0
        nop
        djnz r6, i2c_wb_bit
        setb 0xa0       ; 释放 SDA
        setb 0xa1       ; 第 9 个时钟（ACK）
        nop
        clr 0xa1
        nop
        pop 0x06
        ret
    __endasm;
}

static void oled_cmd(unsigned char c)
{
    i2c_start();
    i2c_write_byte(OLED_ADDR);
    i2c_write_byte(0x00);
    i2c_write_byte(c);
    i2c_stop();
}

static void oled_setpos(unsigned char page, unsigned char col)
{
    i2c_start();
    i2c_write_byte(OLED_ADDR);
    i2c_write_byte(0x00);
    i2c_write_byte(0xB0 | page);
    i2c_write_byte(col & 0x0F);
    i2c_write_byte(0x10 | (col >> 4));
    i2c_stop();
}

void oled_write_block(unsigned char page, unsigned char col, unsigned char len, unsigned char __idata *buf)
{
    unsigned char i;
    oled_setpos(page, col);
    i2c_start();
    i2c_write_byte(OLED_ADDR);
    i2c_write_byte(0x40);
    for (i = 0; i < len; i++) i2c_write_byte(buf[i]);
    i2c_stop();
    /* Mirror the exact GDDRAM block just written to the physical SSD1306. */
    mirror_send_block(page, col, len, buf);
}

void oled_init(void)
{
    oled_cmd(0xAE);
    oled_cmd(0xD5); oled_cmd(0x80);
    oled_cmd(0xA8); oled_cmd(0x3F);
    oled_cmd(0xD3); oled_cmd(0x00);
    oled_cmd(0x40);
    oled_cmd(0x8D); oled_cmd(0x14);
    oled_cmd(0x20); oled_cmd(0x02);
    oled_cmd(0xA1);
    oled_cmd(0xC8);
    oled_cmd(0xDA); oled_cmd(0x12);
    oled_cmd(0x81); oled_cmd(0x8F);
    oled_cmd(0xD9); oled_cmd(0xF1);
    oled_cmd(0xDB); oled_cmd(0x40);
    oled_cmd(0xA4);
    oled_cmd(0xA6);
}

/* 显存写完后才打开显示，避免开机时闪现随机显存内容 */
void oled_on(void)
{
    oled_cmd(0xAF);
    mirror_set_display(1);
}
