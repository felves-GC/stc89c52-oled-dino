#ifndef __OLED_H__
#define __OLED_H__

void oled_init(void);
void oled_on(void);
void oled_write_block(unsigned char page, unsigned char col, unsigned char len, unsigned char __idata *buf);

#endif
