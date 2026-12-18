#include "driver/difftest.h"

#include <dlfcn.h>
#include "Vecos_sim_top__Dpi.h"

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iterator>
#include <map>
#include <string>
#include <vector>

namespace {

constexpr uint32_t kDefaultResetVector = 0x80000000u;
constexpr size_t kPmemSize = 0x08000000u;
constexpr int kGprNum = 32;
constexpr int kCsrNum = 16;
constexpr uint16_t kCsrMstatus = 0x300;
constexpr uint16_t kCsrMtvec = 0x305;
constexpr uint16_t kCsrMepc = 0x341;
constexpr uint16_t kCsrMcause = 0x342;
constexpr uint16_t kCsrMtval = 0x343;
constexpr uint16_t kCsrMarchid = 0xf12;
constexpr uint16_t kCsrMimpid = 0xf13;
constexpr uint32_t kInstEcall = 0x00000073u;
constexpr uint32_t kInstMret = 0x30200073u;
constexpr uint32_t kSocUartData = 0x10000000u;
constexpr uint32_t kNemuSerialData = 0xa00003f8u;

enum DiffDirection {
  kDiffTestToDut = 0,
  kDiffTestToRef = 1,
};

struct CoreContext {
  uint32_t gpr[kGprNum];
  uint32_t csr[kCsrNum];
  uint32_t pc;
};
static_assert(sizeof(CoreContext) == 196 && offsetof(CoreContext, pc) == 192);

using RefMemcpy = void (*)(unsigned int addr, void *buf, size_t n, bool direction);
using RefRegcpy = void (*)(void *dut, bool direction);
using RefExec = void (*)(uint64_t n);
using RefInit = void (*)(int port);

CoreContext g_dut = {};
CoreContext g_ref = {};
void *g_ref_handle = nullptr;
RefMemcpy g_ref_memcpy = nullptr;
RefRegcpy g_ref_regcpy = nullptr;
RefExec g_ref_exec = nullptr;
uint32_t g_reset_vector = kDefaultResetVector;
bool g_enabled = false;
bool g_started = false;
bool g_seen_commit = false;
uint64_t g_commit_count = 0;
uint64_t g_compare_count = 0;
uint32_t g_last_pc = 0;
uint32_t g_last_npc = 0;
uint32_t g_last_inst = 0;
std::vector<uint8_t> g_ref_image;

[[noreturn]] void fatal(const char *msg) {
  std::fprintf(stderr, "[soc-sim][difftest] fatal: %s\n", msg);
  std::exit(1);
}

[[noreturn]] void fatal2(const char *msg, const char *arg) {
  std::fprintf(stderr, "[soc-sim][difftest] fatal: %s%s\n", msg, arg == nullptr ? "" : arg);
  std::exit(1);
}

template <typename T>
const T *array_ptr(svOpenArrayHandle handle, int slots) {
  if (!handle || slots <= 0 || svDimensions(handle) != 1 || svSize(handle, 1) < slots ||
      svSizeOfArray(handle) != sizeof(T) * static_cast<size_t>(svSize(handle, 1))) {
    return nullptr;
  }
  return static_cast<const T *>(svGetArrayPtr(handle));
}

bool load_payload_image(const char *path, uint32_t image_offset) {
  if (path == nullptr || path[0] == '\0') {
    fatal("missing --image for difftest");
  }

  std::ifstream ifs(path, std::ios::binary);
  if (!ifs) {
    fatal2("failed to open image: ", path);
  }

  std::vector<uint8_t> image{std::istreambuf_iterator<char>(ifs), std::istreambuf_iterator<char>()};
  if (image_offset > image.size()) {
    std::fprintf(stderr,
                 "[soc-sim][difftest] image offset 0x%08x is past end of %s (%zu bytes)\n",
                 image_offset,
                 path,
                 image.size());
    return false;
  }

  const size_t payload_size = image.size() - image_offset;
  if (payload_size > kPmemSize) {
    std::fprintf(stderr,
                 "[soc-sim][difftest] payload too large: %zu bytes (max %zu)\n",
                 payload_size,
                 kPmemSize);
    return false;
  }

  g_ref_image.assign(image.begin() + image_offset, image.end());
  std::fprintf(stderr,
               "[soc-sim][difftest] image: %s, offset=0x%08x, payload=%zu bytes, ref_base=0x%08x\n",
               path,
               image_offset,
               g_ref_image.size(),
               g_reset_vector);
  return true;
}

void *load_symbol(const char *name) {
  dlerror();
  void *symbol = dlsym(g_ref_handle, name);
  const char *err = dlerror();
  if (err != nullptr || symbol == nullptr) {
    std::fprintf(stderr, "[soc-sim][difftest] missing symbol %s: %s\n", name, err == nullptr ? "" : err);
    std::exit(1);
  }
  return symbol;
}

uint32_t read_gpr(int idx) {
  return idx >= 0 && idx < kGprNum ? g_dut.gpr[idx] : 0;
}

void update_csr(uint16_t address, uint32_t value) {
  switch (address) {
    case kCsrMepc:
      g_dut.csr[0] = value;
      break;
    case kCsrMcause:
      g_dut.csr[1] = value;
      break;
    case kCsrMtvec:
      g_dut.csr[2] = value;
      break;
    case kCsrMstatus:
      g_dut.csr[3] = value;
      break;
    case kCsrMtval:
      g_dut.csr[4] = value;
      break;
    default:
      break;
  }
}

void apply_commit_state(uint16_t rdidx,
                        uint16_t wen,
                        uint32_t wdata,
                        uint16_t csr_wen,
                        uint16_t csr_waddr,
                        uint32_t csr_wdata) {
  if (wen != 0 && rdidx > 0 && rdidx < kGprNum) {
    g_dut.gpr[rdidx] = wdata;
  }
  g_dut.gpr[0] = 0;
  if (csr_wen != 0) {
    update_csr(csr_waddr, csr_wdata);
  }
}

const char *gpr_name(int idx) {
  static const char *names[kGprNum] = {
      "x0/zero", "x1/ra", "x2/sp", "x3/gp", "x4/tp",  "x5/t0",  "x6/t1",  "x7/t2",
      "x8/s0",   "x9/s1", "x10/a0", "x11/a1", "x12/a2", "x13/a3", "x14/a4", "x15/a5",
      "x16/a6",  "x17/a7", "x18/s2", "x19/s3", "x20/s4", "x21/s5", "x22/s6", "x23/s7",
      "x24/s8",  "x25/s9", "x26/s10", "x27/s11", "x28/t3", "x29/t4", "x30/t5", "x31/t6"};
  return (idx >= 0 && idx < kGprNum) ? names[idx] : "x?";
}

void dump_regs() {
  std::fprintf(stderr, "[DIFFTEST] ===== GPR (DUT vs REF) =====\n");
  for (int i = 0; i < kGprNum; ++i) {
    const uint32_t dut = g_dut.gpr[i];
    const uint32_t ref = g_ref.gpr[i];
    if (dut != ref) {
      std::fprintf(stderr, "  %-8s : DUT=0x%08x REF=0x%08x <== MISMATCH\n", gpr_name(i), dut, ref);
    } else {
      std::fprintf(stderr, "  %-8s : DUT=0x%08x REF=0x%08x\n", gpr_name(i), dut, ref);
    }
  }
}

bool should_skip_csr(uint16_t csr) {
  return csr == kCsrMstatus || csr == kCsrMtvec || csr == kCsrMepc || csr == kCsrMcause ||
         csr == kCsrMtval || csr == kCsrMarchid || csr == kCsrMimpid;
}

bool should_skip_inst(uint32_t instruction) {
  return instruction == kInstEcall || instruction == kInstMret;
}

int32_t decode_store_imm(uint32_t instruction) {
  const uint32_t imm = ((instruction >> 7) & 0x1fu) | (((instruction >> 25) & 0x7fu) << 5);
  return static_cast<int32_t>(imm << 20) >> 20;
}

bool should_skip_mmio_store(uint32_t instruction) {
  if ((instruction & 0x7fu) != 0x23u) {
    return false;
  }
  const uint32_t rs1 = (instruction >> 15) & 0x1fu;
  const uint32_t addr = read_gpr(static_cast<int>(rs1)) + static_cast<uint32_t>(decode_store_imm(instruction));
  return addr == kSocUartData || addr == kNemuSerialData;
}

// Both DPI interfaces produce one ordered event per retired RV32 instruction.
struct Commit {
  uint32_t pc, npc, insn, rd, data;
  bool skip = false, irq = false, csr_write = false;
  uint16_t csr = 0;
  uint32_t csr_data = 0;
  bool rvfi = false, trap = false, halt = false;
  uint32_t address = 0, rmask = 0, wmask = 0, load = 0, store = 0;
};

std::map<std::string, uint64_t> g_skipped;
std::ofstream g_trace;

void trace_commit(const Commit &c, const char *result) {
  if (!g_trace.is_open()) return;
  g_trace << R"({"seq":)" << g_commit_count - 1 << R"(,"pc":)" << c.pc
          << R"(,"next_pc":)" << c.npc << R"(,"insn":)" << c.insn
          << R"(,"rd":)" << c.rd << R"(,"data":)" << (c.rd ? c.data : 0)
          << R"(,"result":")" << result << '"';
  if (c.rvfi) {
    g_trace << R"(,"trap":)" << c.trap << R"(,"intr":)" << c.irq << R"(,"halt":)" << c.halt
            << R"(,"memory":{"address":)" << c.address << R"(,"reads":)" << c.rmask
            << R"(,"writes":)" << c.wmask << R"(,"load":)" << c.load
            << R"(,"store":)" << c.store << '}';
  } else {
    g_trace << R"(,"irq_en":)" << c.irq;
    if (c.csr_write) g_trace << R"(,"csr":)" << c.csr << R"(,"csr_data":)" << c.csr_data;
  }
  g_trace << "}\n";
  if (!g_trace) fatal("failed to write commit trace");
}

int mismatch(const Commit &c, const char *field, uint64_t expected, uint64_t actual) {
  std::fprintf(stderr,
      "[DIFFTEST] %s mismatch at pc=0x%08x seq=%llu insn=0x%08x rd=%u expected=0x%08llx actual=0x%08llx\n",
      field, c.pc, static_cast<unsigned long long>(g_commit_count - 1), c.insn, c.rd,
      static_cast<unsigned long long>(expected), static_cast<unsigned long long>(actual));
  trace_commit(c, "mismatch");
  if (g_trace.is_open()) g_trace.flush();
  dump_regs();
  return 1;
}

const char *skip_reason(const Commit &c) {
  if (!g_started && c.pc < g_reset_vector) return "boot";
  if (c.skip) return "adapter";
  if (c.irq) return "interrupt";
  if (should_skip_inst(c.insn)) return "system";
  if (c.csr_write && should_skip_csr(c.csr)) return "csr";
  if (should_skip_mmio_store(c.insn)) return "uart";
  return nullptr;
}

int compare_commit(const Commit &c, uint64_t order) {
  g_seen_commit = true;
  ++g_commit_count;
  g_last_pc = c.pc;
  g_last_npc = c.npc;
  g_last_inst = c.insn;
  if (order != g_commit_count - 1) return mismatch(c, "order", g_commit_count - 1, order);
  if (c.rd >= kGprNum) return mismatch(c, "rd_limit", kGprNum - 1, c.rd);
  if (c.trap || c.halt) return mismatch(c, "unexpected_trap_or_halt", 0, 1);

  // Snapshot boot state BEFORE the first program instruction. Never use its
  // writeback to seed the reference, even if several slots retire together.
  if (!g_started && c.pc >= g_reset_vector) {
    g_started = true;
    g_dut.pc = g_reset_vector;
    g_ref_regcpy(&g_dut, kDiffTestToRef);
    g_ref_regcpy(&g_ref, kDiffTestToDut);
    std::fprintf(stderr, "[soc-sim][difftest] compare starts at pc=0x%08x source=%s\n",
                 c.pc, c.rvfi ? "rvfi" : "difftest_step");
  }
  if (g_started && !c.irq && c.pc != g_ref.pc) return mismatch(c, "pc", g_ref.pc, c.pc);
  const char *reason = skip_reason(c);
  apply_commit_state(c.rd, c.rd != 0, c.data, c.csr_write, c.csr, c.csr_data);
  g_dut.pc = c.npc;
  if (reason) {
    ++g_skipped[reason];
    trace_commit(c, reason);
    if (g_started) {
      g_ref_regcpy(&g_dut, kDiffTestToRef);
      g_ref_regcpy(&g_ref, kDiffTestToDut);
    }
    return 0;
  }

  try {
    g_ref_exec(1);
    g_ref_regcpy(&g_ref, kDiffTestToDut);
  } catch (...) {
    std::fprintf(stderr, "[DIFFTEST] reference threw at pc=0x%08x inst=0x%08x\n", c.pc, c.insn);
    return 1;
  }
  if (c.npc != g_ref.pc) return mismatch(c, "next_pc", g_ref.pc, c.npc);
  for (int i = 0; i < kGprNum; ++i) {
    if (g_dut.gpr[i] != g_ref.gpr[i]) {
      const std::string field = "x" + std::to_string(i);
      return mismatch(c, field.c_str(), g_ref.gpr[i], g_dut.gpr[i]);
    }
  }
  ++g_compare_count;
  trace_commit(c, "compared");
  return 0;
}

}  // namespace

void difftest_configure(const Vecos_sim_top *top,
                        const char *ref_so_file,
                        const char *image_file,
                        uint32_t image_offset,
                        uint32_t reset_vector) {
  if (top == nullptr) {
    fatal("top is null");
  }
  if (ref_so_file == nullptr || ref_so_file[0] == '\0') {
    fatal("missing reference shared object");
  }
  if (reset_vector == 0) {
    reset_vector = kDefaultResetVector;
  }

  g_reset_vector = reset_vector;
  g_ref_handle = dlopen(ref_so_file, RTLD_LAZY | RTLD_LOCAL);
  if (g_ref_handle == nullptr) {
    fatal2("dlopen failed: ", dlerror());
  }

  g_ref_memcpy = reinterpret_cast<RefMemcpy>(load_symbol("difftest_memcpy"));
  g_ref_regcpy = reinterpret_cast<RefRegcpy>(load_symbol("difftest_regcpy"));
  g_ref_exec = reinterpret_cast<RefExec>(load_symbol("difftest_exec"));
  RefInit ref_init = reinterpret_cast<RefInit>(load_symbol("difftest_init"));

  if (!load_payload_image(image_file, image_offset)) {
    std::exit(1);
  }

  std::memset(&g_dut, 0, sizeof(g_dut));
  std::memset(&g_ref, 0, sizeof(g_ref));
  g_dut.pc = g_reset_vector;
  g_ref.pc = g_reset_vector;
  g_dut.csr[3] = 0x1800u;
  g_ref.csr[3] = 0x1800u;

  std::fprintf(stderr, "[soc-sim][difftest] ref: %s\n", ref_so_file);
  ref_init(80);
  // Check the register transfer before executing any payload instructions.
  // Restore the reset state below so the probe never seeds the comparison.
  CoreContext probe = g_ref;
  probe.pc += 4;
  for (int i = 1; i < kGprNum; ++i) probe.gpr[i] = 0x12340000u + i;
  CoreContext observed{};
  g_ref_regcpy(&probe, kDiffTestToRef);
  g_ref_regcpy(&observed, kDiffTestToDut);
  if (observed.pc != g_reset_vector + 4 || observed.gpr[0] != 0 ||
      observed.csr[3] != g_ref.csr[3]) fatal("reference ABI mismatch: pc, x0 or mstatus");
  for (int i = 1; i < kGprNum; ++i) {
    if (observed.gpr[i] != 0x12340000u + i) fatal("reference ABI mismatch: GPR round trip");
  }
  std::fprintf(stderr, "[soc-sim][difftest] register round trip passed\n");
  if (!g_ref_image.empty()) {
    g_ref_memcpy(g_reset_vector, g_ref_image.data(), g_ref_image.size(), kDiffTestToRef);
  }
  g_ref_regcpy(&g_ref, kDiffTestToRef);
  g_enabled = true;
  g_started = false;
  g_skipped.clear();
  g_seen_commit = false;
  g_commit_count = 0;
  g_compare_count = 0;
  g_last_pc = 0;
  g_last_npc = 0;
  g_last_inst = 0;
  std::fprintf(stderr, "[soc-sim][difftest] enabled\n");
}

void difftest_open_trace(const char *path) {
  g_trace.open(path);
  if (!g_trace) fatal2("cannot open commit trace: ", path);
}

bool difftest_enabled() {
  return g_enabled;
}

bool difftest_check_complete() {
  if (!g_enabled || g_compare_count == 0) {
    std::fprintf(stderr,
                 "[soc-sim][difftest] incomplete: no architectural instruction was compared\n");
    difftest_dump_progress();
    return false;
  }
  if (g_trace.is_open()) {
    g_trace.close();
    if (!g_trace) fatal("failed to close commit trace");
  }
  uint64_t accounted = g_compare_count;
  for (const auto &entry : g_skipped) {
    accounted += entry.second;
    std::fprintf(stderr, "[soc-sim][difftest] skipped: reason=%s count=%llu\n",
                 entry.first.c_str(), static_cast<unsigned long long>(entry.second));
  }
  if (accounted != g_commit_count) fatal("inconsistent retirement counts");
  std::fprintf(stderr,
               "[soc-sim][difftest] passed: commits=%llu compared=%llu\n",
               static_cast<unsigned long long>(g_commit_count),
               static_cast<unsigned long long>(g_compare_count));
  return true;
}

void difftest_dump_progress() {
  if (!g_enabled) {
    return;
  }
  if (!g_seen_commit) {
    std::fprintf(stderr, "[soc-sim][difftest] progress: no committed instruction observed\n");
    return;
  }
  std::fprintf(stderr,
               "[soc-sim][difftest] progress: commits=%llu started=%u last_pc=0x%08x last_npc=0x%08x last_inst=0x%08x\n",
               static_cast<unsigned long long>(g_commit_count),
               static_cast<unsigned>(g_started),
               g_last_pc,
               g_last_npc,
               g_last_inst);
}

extern "C" int difftest_step(int n,
                             const svOpenArrayHandle pc_h,
                             const svOpenArrayHandle npc_h,
                             const svOpenArrayHandle inst_h,
                             const svOpenArrayHandle rdidx_h,
                             const svOpenArrayHandle wen_h,
                             const svOpenArrayHandle wdata_h,
                             const svOpenArrayHandle commit_h,
                             const svOpenArrayHandle skip_h,
                             const svOpenArrayHandle csr_wen_h,
                             const svOpenArrayHandle csr_wdata_h,
                             const svOpenArrayHandle csr_waddr_h,
                             const svOpenArrayHandle irq_en_h) {
  if (!g_enabled) {
    return 0;
  }

  const uint32_t *pc = array_ptr<uint32_t>(pc_h, n);
  const uint32_t *npc = array_ptr<uint32_t>(npc_h, n);
  const uint32_t *inst = array_ptr<uint32_t>(inst_h, n);
  const uint16_t *rdidx = array_ptr<uint16_t>(rdidx_h, n);
  const uint16_t *wen = array_ptr<uint16_t>(wen_h, n);
  const uint32_t *wdata = array_ptr<uint32_t>(wdata_h, n);
  const uint16_t *commit = array_ptr<uint16_t>(commit_h, n);
  const uint16_t *skip = array_ptr<uint16_t>(skip_h, n);
  const uint16_t *csr_wen = array_ptr<uint16_t>(csr_wen_h, n);
  const uint32_t *csr_wdata = array_ptr<uint32_t>(csr_wdata_h, n);
  const uint16_t *csr_waddr = array_ptr<uint16_t>(csr_waddr_h, n);
  const uint16_t *irq_en = array_ptr<uint16_t>(irq_en_h, n);

  if (pc == nullptr || npc == nullptr || inst == nullptr || rdidx == nullptr || wen == nullptr ||
      wdata == nullptr || commit == nullptr || skip == nullptr || csr_wen == nullptr ||
      csr_wdata == nullptr || csr_waddr == nullptr || irq_en == nullptr) {
    std::fprintf(stderr, "[soc-sim][difftest] invalid DPI array layout or slot count (%d)\n", n);
    return 1;
  }

  for (int i = 0; i < n; ++i) {
    if (!commit[i]) continue;
    const Commit c{pc[i], npc[i], inst[i], wen[i] ? uint32_t(rdidx[i]) : 0u, wdata[i],
                   skip[i] != 0, irq_en[i] != 0, csr_wen[i] != 0, csr_waddr[i], csr_wdata[i]};
    if (compare_commit(c, g_commit_count)) return 1;
  }
  return 0;
}

extern "C" int difftest_rvfi_step(unsigned long long order, unsigned pc, unsigned npc,
                                  unsigned insn, unsigned rd, unsigned data, unsigned trap,
                                  unsigned intr, unsigned halt, unsigned addr, unsigned rmask,
                                  unsigned wmask, unsigned load, unsigned store) {
  if (!g_enabled) return 0;
  Commit c{pc, npc, insn, rd, data};
  c.rvfi = true;
  c.trap = trap;
  c.irq = intr;
  c.halt = halt;
  c.address = addr;
  c.rmask = rmask;
  c.wmask = wmask;
  c.load = load;
  c.store = store;
  return compare_commit(c, order);
}
