/* Lossless encoding of bottom-up BGR24 screenshot blocks. GPLv3. */
#pragma once
#include <stdint.h>

// Both buffers have room for 'size' bytes, a whole number of pixels.
// Return the raw size if compression would not make the block smaller.
static inline uint32_t RcRle_Encode(uint8_t *dest, const uint8_t *src, uint32_t size)
{
    uint32_t written = 0;
    for(uint32_t pos = 0; pos < size;)
    {
        if(written + 4 >= size)
            return size;
        const uint8_t *pixel = src + pos;
        uint32_t count = 1;
        pos += 3;
        while(pos < size && count < 255 && src[pos] == pixel[0] &&
              src[pos + 1] == pixel[1] && src[pos + 2] == pixel[2])
        {
            count++;
            pos += 3;
        }
        dest[written++] = (uint8_t)count;
        dest[written++] = pixel[0];
        dest[written++] = pixel[1];
        dest[written++] = pixel[2];
    }
    return written;
}
