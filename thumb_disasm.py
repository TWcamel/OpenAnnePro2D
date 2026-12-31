#!/usr/bin/env python3
"""Complete ARMv6-M (Cortex-M0/M0+) Thumb disassembler for HT32F52352 firmware analysis."""
import struct
import sys

REGS = ["r0","r1","r2","r3","r4","r5","r6","r7","r8","r9","r10","r11","r12","sp","lr","pc"]
COND = ["eq","ne","cs","cc","mi","pl","vs","vc","hi","ls","ge","lt","gt","le","al","??"]

def sext(val, bits):
    if val & (1 << (bits - 1)):
        return val - (1 << bits)
    return val

def reglist_str(mask, extra=None):
    rs = [REGS[i] for i in range(8) if mask & (1 << i)]
    if extra:
        rs.append(extra)
    return "{" + ", ".join(rs) + "}"

def disasm_one(buf, offset, base=0x4000):
    addr = base + offset
    if offset + 2 > len(buf):
        return 2, f".byte 0x{buf[offset]:02x}", None
    hw = struct.unpack_from("<H", buf, offset)[0]

    # Check 32-bit Thumb-2 (ARMv6-M only has BL, MRS, MSR, DSB/DMB/ISB, UDF)
    top5 = hw >> 11
    if top5 in (0b11101, 0b11110, 0b11111):
        if offset + 4 > len(buf):
            return 2, f".hword 0x{hw:04x}", None
        hw2 = struct.unpack_from("<H", buf, offset + 2)[0]
        # BL: 11110 S imm10 | 11 J1 1 J2 imm11
        if (hw & 0xF800) == 0xF000 and (hw2 & 0xD000) == 0xD000:
            S = (hw >> 10) & 1
            imm10 = hw & 0x3FF
            J1 = (hw2 >> 13) & 1
            J2 = (hw2 >> 11) & 1
            imm11 = hw2 & 0x7FF
            I1 = 1 - (J1 ^ S)
            I2 = 1 - (J2 ^ S)
            imm = (S << 24) | (I1 << 23) | (I2 << 22) | (imm10 << 12) | (imm11 << 1)
            imm = sext(imm, 25)
            target = (addr + 4 + imm) & 0xFFFFFFFF
            return 4, f"bl      0x{target:06x}", ("bl", target)
        if (hw & 0xFFF0) == 0xF380 and (hw2 & 0xFF00) == 0x8800:
            rn = hw & 0xF
            sysm = hw2 & 0xFF
            return 4, f"msr     0x{sysm:02x}, {REGS[rn]}", None
        if hw == 0xF3EF and (hw2 & 0xF000) == 0x8000:
            rd = (hw2 >> 8) & 0xF
            sysm = hw2 & 0xFF
            return 4, f"mrs     {REGS[rd]}, 0x{sysm:02x}", None
        if hw == 0xF3BF:
            op = (hw2 >> 4) & 0xF
            opt = hw2 & 0xF
            m = {4:"dsb", 5:"dmb", 6:"isb"}.get(op, f"barrier.{op}")
            return 4, f"{m:7s} #{opt}", None
        return 4, f".word32 0x{hw:04x}{hw2:04x}", None

    # 16-bit Thumb-1 instructions
    if (hw >> 13) == 0b000:
        op = (hw >> 11) & 3
        if op != 3:
            mnem = ["lsls","lsrs","asrs"][op]
            imm5 = (hw >> 6) & 0x1F
            rm = (hw >> 3) & 7
            rd = hw & 7
            if op in (1, 2) and imm5 == 0:
                imm5 = 32
            return 2, f"{mnem:7s} {REGS[rd]}, {REGS[rm]}, #{imm5}", None
        else:
            op2 = (hw >> 9) & 3
            rn = (hw >> 3) & 7
            rd = hw & 7
            rm_imm = (hw >> 6) & 7
            if op2 == 0:
                return 2, f"adds    {REGS[rd]}, {REGS[rn]}, {REGS[rm_imm]}", None
            elif op2 == 1:
                return 2, f"subs    {REGS[rd]}, {REGS[rn]}, {REGS[rm_imm]}", None
            elif op2 == 2:
                return 2, f"adds    {REGS[rd]}, {REGS[rn]}, #{rm_imm}", None
            else:
                return 2, f"subs    {REGS[rd]}, {REGS[rn]}, #{rm_imm}", None

    if (hw >> 13) == 0b001:
        op = (hw >> 11) & 3
        rd = (hw >> 8) & 7
        imm8 = hw & 0xFF
        mnem = ["movs","cmp","adds","subs"][op]
        return 2, f"{mnem:7s} {REGS[rd]}, #0x{imm8:x}", None

    if (hw >> 10) == 0b010000:
        op = (hw >> 6) & 0xF
        rm = (hw >> 3) & 7
        rd = hw & 7
        mnems = ["ands","eors","lsls","lsrs","asrs","adcs","sbcs","rors",
                 "tst","rsbs","cmp","cmn","orrs","muls","bics","mvns"]
        if op == 9:
            return 2, f"rsbs    {REGS[rd]}, {REGS[rm]}, #0", None
        return 2, f"{mnems[op]:7s} {REGS[rd]}, {REGS[rm]}", None

    if (hw >> 10) == 0b010001:
        op = (hw >> 8) & 3
        if op == 3:
            rm = (hw >> 3) & 0xF
            L = (hw >> 7) & 1
            return 2, f"{'blx' if L else 'bx':7s} {REGS[rm]}", ("bx", REGS[rm]) if not L else ("blx", REGS[rm])
        dn = (hw >> 7) & 1
        rm = (hw >> 3) & 0xF
        rd = (dn << 3) | (hw & 7)
        mnem = ["add","cmp","mov"][op]
        return 2, f"{mnem:7s} {REGS[rd]}, {REGS[rm]}", None

    if (hw >> 11) == 0b01001:
        rt = (hw >> 8) & 7
        imm8 = hw & 0xFF
        lit_addr = ((addr + 4) & ~3) + (imm8 << 2)
        lit_off = lit_addr - base
        if 0 <= lit_off <= len(buf) - 4:
            val = struct.unpack_from("<I", buf, lit_off)[0]
            return 2, f"ldr     {REGS[rt]}, [pc, #0x{imm8<<2:x}]  ; =0x{val:08x} (@0x{lit_addr:06x})", ("lit", val)
        return 2, f"ldr     {REGS[rt]}, [pc, #0x{imm8<<2:x}]  ; (@0x{lit_addr:06x})", None

    if (hw >> 12) == 0b0101:
        op = (hw >> 9) & 7
        rm = (hw >> 6) & 7
        rn = (hw >> 3) & 7
        rt = hw & 7
        mnems = ["str","strh","strb","ldrsb","ldr","ldrh","ldrb","ldrsh"]
        return 2, f"{mnems[op]:7s} {REGS[rt]}, [{REGS[rn]}, {REGS[rm]}]", None

    if (hw >> 13) == 0b011:
        B = (hw >> 12) & 1
        L = (hw >> 11) & 1
        imm5 = (hw >> 6) & 0x1F
        rn = (hw >> 3) & 7
        rt = hw & 7
        scale = 1 if B else 4
        mnem = ("ldrb" if B else "ldr") if L else ("strb" if B else "str")
        return 2, f"{mnem:7s} {REGS[rt]}, [{REGS[rn]}, #0x{imm5*scale:x}]", None

    if (hw >> 12) == 0b1000:
        L = (hw >> 11) & 1
        imm5 = (hw >> 6) & 0x1F
        rn = (hw >> 3) & 7
        rt = hw & 7
        mnem = "ldrh" if L else "strh"
        return 2, f"{mnem:7s} {REGS[rt]}, [{REGS[rn]}, #0x{imm5*2:x}]", None

    if (hw >> 12) == 0b1001:
        L = (hw >> 11) & 1
        rt = (hw >> 8) & 7
        imm8 = hw & 0xFF
        mnem = "ldr" if L else "str"
        return 2, f"{mnem:7s} {REGS[rt]}, [sp, #0x{imm8*4:x}]", None

    if (hw >> 12) == 0b1010:
        SP = (hw >> 11) & 1
        rd = (hw >> 8) & 7
        imm8 = hw & 0xFF
        if SP:
            return 2, f"add     {REGS[rd]}, sp, #0x{imm8*4:x}", None
        else:
            target = ((addr + 4) & ~3) + (imm8 << 2)
            return 2, f"adr     {REGS[rd]}, 0x{target:06x}", ("adr", target)

    if (hw >> 12) == 0b1011:
        if (hw >> 8) == 0xB0:
            sub = (hw >> 7) & 1
            imm7 = (hw & 0x7F) * 4
            return 2, f"{'sub' if sub else 'add':7s} sp, #0x{imm7:x}", None
        if (hw >> 8) == 0xB2:
            op = (hw >> 6) & 3
            rm = (hw >> 3) & 7
            rd = hw & 7
            mnem = ["sxth","sxtb","uxth","uxtb"][op]
            return 2, f"{mnem:7s} {REGS[rd]}, {REGS[rm]}", None
        if (hw >> 9) == 0b1011010:
            M = (hw >> 8) & 1
            return 2, f"push    {reglist_str(hw & 0xFF, 'lr' if M else None)}", ("push", hw & 0x1FF)
        if (hw >> 9) == 0b1011110:
            P = (hw >> 8) & 1
            return 2, f"pop     {reglist_str(hw & 0xFF, 'pc' if P else None)}", ("pop", hw & 0x1FF)
        if (hw >> 8) == 0xBA:
            op = (hw >> 6) & 3
            rm = (hw >> 3) & 7
            rd = hw & 7
            mnem = ["rev","rev16","??","revsh"][op]
            return 2, f"{mnem:7s} {REGS[rd]}, {REGS[rm]}", None
        if (hw >> 8) == 0xBE:
            return 2, f"bkpt    #0x{hw & 0xFF:02x}", None
        if (hw & 0xFFE8) == 0xB660:
            im = (hw >> 4) & 1
            return 2, f"cps{'id' if im else 'ie'}   i", None
        if hw == 0xBF00: return 2, "nop", None
        if hw == 0xBF10: return 2, "yield", None
        if hw == 0xBF20: return 2, "wfe", None
        if hw == 0xBF30: return 2, "wfi", None
        if hw == 0xBF40: return 2, "sev", None
        return 2, f".hword  0x{hw:04x}", None

    if (hw >> 12) == 0b1100:
        L = (hw >> 11) & 1
        rn = (hw >> 8) & 7
        mask = hw & 0xFF
        bang = "" if (L and (mask & (1 << rn))) else "!"
        return 2, f"{'ldm' if L else 'stm':7s} {REGS[rn]}{bang}, {reglist_str(mask)}", None

    if (hw >> 12) == 0b1101:
        cond = (hw >> 8) & 0xF
        if cond == 0xF:
            return 2, f"svc     #0x{hw & 0xFF:02x}", None
        if cond == 0xE:
            return 2, f"udf     #0x{hw & 0xFF:02x}", None
        imm8 = sext(hw & 0xFF, 8) << 1
        target = addr + 4 + imm8
        return 2, f"b{COND[cond]:6s} 0x{target:06x}", ("bcc", target)

    if (hw >> 11) == 0b11100:
        imm11 = sext(hw & 0x7FF, 11) << 1
        target = addr + 4 + imm11
        return 2, f"b       0x{target:06x}", ("b", target)

    return 2, f".hword  0x{hw:04x}", None

def disasm_range(buf, start_addr, end_addr, base=0x4000):
    off = start_addr - base
    end_off = min(len(buf), end_addr - base)
    lines = []
    while off < end_off:
        sz, text, meta = disasm_one(buf, off, base)
        raw = buf[off:off+sz]
        raw_s = "".join(f"{b:02x}" for b in raw)
        lines.append(f"0x{base+off:06x}:  {raw_s:<8s}  {text}")
        off += sz
    return "\n".join(lines)

if __name__ == "__main__":
    fn = sys.argv[1]
    start = int(sys.argv[2], 0)
    end = int(sys.argv[3], 0)
    base = int(sys.argv[4], 0) if len(sys.argv) > 4 else 0x4000
    buf = open(fn, "rb").read()
    print(disasm_range(buf, start, end, base))
