#ifndef RPKRKR_TJS_VM_H
#define RPKRKR_TJS_VM_H

#include "tjs_native.h"

/* Validate TJS2100 instruction layout or execute a VM instruction packet. */
RPKRKR_TJS_EXPORT uint32_t rpkrkr_tjs_vm_packet(uint8_t *packet, uint32_t bytes);

#endif
