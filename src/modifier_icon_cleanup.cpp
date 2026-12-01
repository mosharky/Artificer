// Destroys the province modifier icons (province_modifier_item) that EU4 keeps
// after the province view stops showing them.
//
// The province view lists its modifier icons in an overlapping elements box
// ("modifiers" in interface/provinceview.gui): each item of the box's list holds
// one icon window. Every time the view shows a province, the box drops its items
// and makes new ones with new windows. The old windows are hidden but never
// destroyed: they stay in the GUI manager's registry, and their render nodes stay
// children of the root render node, which the renderer walks every frame
// (0x14DD7A0). After a few hours of play that is tens of thousands of windows and
// several milliseconds a frame (docs/modifier-icon-leak.md).
//
// About every two seconds, after a frame on the main thread, this reads the
// windows every overlapping elements box lists. The .gui definition of a listed
// province_modifier_item window tells the icons apart: a hidden window with that
// definition, listed by no box for three checks in a row, is destroyed through
// its own Destroy (widget slot 0x78), as the game destroys the icons it frees
// itself; the GUI manager's sweep then deletes it and its children.
//
// While a save loads, a box can be half built or half torn down, with garbage in
// its list (that crashed the first version). Every pointer read from a box or a
// definition is guarded; a fault abandons the check, and repeated faults turn the
// cleanup off for the session. Windows from before the session are left alone,
// and the checks start a few seconds into it.
#include "modifier_icon_cleanup.hpp"

#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>

#include <anvil/anvil.hpp>
#include <anvil/anvil_game.h>

#include "settings.gen.hpp"
#include "symbols.gen.hpp"

#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace artificer {
namespace {

using Addr = std::uintptr_t;

constexpr std::uint64_t kFramesPerCheck = 120;  // about every two seconds
constexpr int kStaleChecks = 3;                 // checks in a row unlisted and hidden before the destroy
constexpr int kSettleChecks = 5;                // checks to skip after a session starts
constexpr int kMaxFaults = 3;                   // guarded reads that fault before the cleanup stops for the session
constexpr int kMaxListNodes = 10000;            // a box lists a dozen; bounds the walks
constexpr std::string_view kIconName = "province_modifier_item";

template <class T> T At(Addr address) { return *reinterpret_cast<const T*>(address); }

// Reads memory the game may have freed or not yet filled; false on an access violation.
bool TryRead(Addr address, void* out, std::size_t size) noexcept {
    __try {
        std::memcpy(out, reinterpret_cast<const void*>(address), size);
        return true;
    } __except (GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ? EXCEPTION_EXECUTE_HANDLER
                                                                 : EXCEPTION_CONTINUE_SEARCH) {
        return false;
    }
}

bool TryAddr(Addr address, Addr& out) noexcept { return TryRead(address, &out, sizeof out); }

// Whether the MSVC std::string at s holds `text`: in place up to 15 characters, else
// through a pointer; size +0x10, capacity +0x18. False when a read faults.
bool TryStringIs(Addr s, std::string_view text) noexcept {
    std::uint64_t head[4];
    if (!TryRead(s, head, sizeof head) || head[2] != text.size()) return false;
    char buffer[64];
    if (text.size() > sizeof buffer) return false;
    const Addr chars = head[3] < 16 ? s : static_cast<Addr>(head[0]);
    return TryRead(chars, buffer, text.size()) && std::memcmp(buffer, text.data(), text.size()) == 0;
}

// Offsets from symbols.toml; the RVAs are made absolute once the plugin loads.
struct Layout {
    Addr manager = 0;       // global: the GUI manager, 0 before it exists
    Addr window_vtable = 0;
    Addr box_vtable = 0;
    Addr list_vtable = 0;   // the box's item list object
    std::uint64_t registry_begin = sym::widget_registry.begin;  // manager: std::vector<widget*>
    std::uint64_t registry_end = sym::widget_registry.end;
    std::uint64_t own_name = sym::window_name_slot.override;    // window: std::string, empty unless set
    std::uint64_t definition = sym::window_name_slot.definition;  // window: its .gui definition
    std::uint64_t definition_name = sym::type_name_slot.head;    // definition: std::string
    std::uint64_t list_object = sym::overlapping_box_find_child.list_object;  // box: the item list object
    std::uint64_t list_head = sym::type_name_slot.head;          // list object: the list (its slot 0x58)
    std::uint64_t first = sym::overlapping_box_find_child.first;  // list: first node
    std::uint64_t next = sym::overlapping_box_find_child.next;    // node: {item, next}
    std::uint64_t item_window = sym::overlapping_box_find_child.item_window;  // item: its window's full object
    // window_destroy_thunk adds this signed byte to a widget to reach its full object
    std::ptrdiff_t widget_from_full = -static_cast<std::int8_t>(sym::window_destroy_thunk.full_object);
    std::uint64_t dead = sym::widget_dead.dead;
    std::uint64_t visible = sym::widget_visible.visible;
};

Layout g_layout;
decltype(sym::window_destroy_thunk)::Pointer g_destroy = nullptr;
const AnvilGameService* g_game = nullptr;  // anvil-game: whether a session runs

// Per session (a load frees the .gui definitions and the windows):
std::uint64_t g_session = 0;
int g_checks = 0;                         // checks since the session started
int g_faults = 0;                         // guarded reads that faulted
std::unordered_set<Addr> g_earlier;       // widgets that were there at the first check: left alone
std::unordered_set<Addr> g_icon_definitions;  // province_modifier_item's definitions, from listed windows
std::unordered_set<Addr> g_other_definitions;  // definitions of other listed windows, so each is read once
std::unordered_map<Addr, int> g_stale;    // icon window -> checks in a row unlisted and hidden
std::uint64_t g_destroyed = 0;            // for the whole process

void StartSession(std::uint64_t session) {
    g_session = session;
    g_checks = 0;
    g_faults = 0;
    g_earlier.clear();
    g_icon_definitions.clear();
    g_other_definitions.clear();
    g_stale.clear();
}

// What the last unreadable box or window was, for the log.
struct FaultInfo {
    const char* step = "";
    Addr object = 0;
    Addr address = 0;
    int index = 0;
};
FaultInfo g_fault;

bool Failed(const char* step, Addr object, Addr address, int index = 0) {
    g_fault = {step, object, address, index};
    return false;
}

// A guarded read faulted: abandon this check; after a few, stop for the session.
void Fault(const char* where) {
    ++g_faults;
    anvil::Host{}.info("province modifier icon cleanup: {} unreadable ({} of {:#x}, node {}, at {:#x})", where,
                       g_fault.step, g_fault.object, g_fault.index, g_fault.address);
    if (g_faults == kMaxFaults) {
        anvil::Host{}.warn("province modifier icon cleanup: {} unreadable {} times; off until the next session",
                           where, g_faults);
    }
}

// The windows (widget pointers) one box lists; false when its list is unreadable.
bool ReadBox(Addr box, std::unordered_set<Addr>& listed) {
    const Layout& l = g_layout;
    const Addr list_object = box + l.list_object;
    Addr vtable = 0, node = 0;
    if (!TryAddr(list_object, vtable)) return Failed("list object", box, list_object);
    if (vtable != l.list_vtable) return Failed("list object vtable", box, vtable);  // another kind of list
    if (!TryAddr(list_object + l.list_head + l.first, node)) return Failed("first node", box, list_object);
    for (int i = 0; node != 0; ++i) {
        Addr item = 0, full = 0;
        if (i == kMaxListNodes) return Failed("list length", box, node, i);
        if (!TryAddr(node, item)) return Failed("node", box, node, i);
        if (item != 0) {
            if (!TryAddr(item + l.item_window, full)) return Failed("item", box, item, i);
            if (full != 0) listed.insert(full + l.widget_from_full);
        }
        if (!TryAddr(node + l.next, node)) return Failed("next", box, node, i);
    }
    return true;
}

// Notes the definitions of listed windows: their windows are live, so are they.
bool LearnDefinitions(const std::unordered_set<Addr>& listed) {
    const Layout& l = g_layout;
    for (const Addr window : listed) {
        Addr vtable = 0, definition = 0;
        if (!TryAddr(window, vtable)) return Failed("window", window, window);
        if (vtable != l.window_vtable) continue;
        if (!TryAddr(window + l.definition, definition)) return Failed("definition", window, window);
        if (definition == 0 || g_icon_definitions.contains(definition) || g_other_definitions.contains(definition))
            continue;
        (TryStringIs(definition + l.definition_name, kIconName) ? g_icon_definitions : g_other_definitions)
            .insert(definition);
    }
    return true;
}

// Main thread, after a frame.
void Check() {
    if (!cfg::clean_modifier_icons.get()) return;
    const std::uint64_t session = g_game->session(nullptr);
    if (session == 0) return;
    if (session != g_session) StartSession(session);
    if (g_faults >= kMaxFaults || ++g_checks <= kSettleChecks) return;

    const Layout& l = g_layout;
    const Addr manager = At<Addr>(l.manager);
    if (manager == 0) return;
    const auto* begin = At<const Addr*>(manager + l.registry_begin);
    const auto* end = At<const Addr*>(manager + l.registry_end);
    if (begin == nullptr || end < begin) return;
    const bool first = g_earlier.empty();
    if (first) g_earlier.insert(begin, end);

    const auto started = std::chrono::steady_clock::now();
    std::unordered_set<Addr> listed;  // windows some box lists
    std::vector<Addr> hidden_windows;
    for (const Addr* p = begin; p != end; ++p) {
        const Addr widget = *p;
        if (widget == 0 || At<std::uint8_t>(widget + l.dead) != 0) continue;
        const Addr vtable = At<Addr>(widget);
        if (vtable == l.box_vtable) {
            if (!ReadBox(widget, listed)) return Fault("an overlapping elements box's list");
        } else if (vtable == l.window_vtable && At<std::uint8_t>(widget + l.visible) == 0 && !first &&
                   !g_earlier.contains(widget)) {
            hidden_windows.push_back(widget);
        }
    }
    if (!LearnDefinitions(listed)) return Fault("a listed window");
    if (g_icon_definitions.empty()) return;  // no icon listed yet this session: none to tell apart

    std::unordered_map<Addr, int> stale;  // only the windows still hidden and unlisted carry their count
    std::vector<Addr> destroy;
    for (const Addr window : hidden_windows) {
        if (listed.contains(window)) continue;
        if (!g_icon_definitions.contains(At<Addr>(window + l.definition))) continue;
        if (At<std::uint64_t>(window + l.own_name + 0x10) != 0) continue;  // renamed: not the plain .gui window
        const auto it = g_stale.find(window);
        const int checks = (it == g_stale.end() ? 0 : it->second) + 1;
        if (checks >= kStaleChecks) {
            destroy.push_back(window);
        } else {
            stale.emplace(window, checks);
        }
    }
    g_stale = std::move(stale);

    for (const Addr window : destroy) g_destroy(reinterpret_cast<void*>(window));
    if (destroy.empty()) return;
    const std::uint64_t before = g_destroyed;
    g_destroyed += destroy.size();
    // A line for the first deletes and then one per 1000.
    if (before == 0 || before / 1000 != g_destroyed / 1000) {
        const auto ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - started).count();
        anvil::Host{}.info("deleted {} stale province modifier icons so far ({} widgets checked in {:.1f} ms)",
                           g_destroyed, end - begin, ms);
    }
}

}  // namespace

void StartModifierIconCleanup(const anvil::Host& host) {
    g_game = host.service<AnvilGameService>(ANVIL_GAME_SERVICE, ANVIL_GAME_SERVICE_VERSION);
    if (g_game == nullptr) {
        throw anvil::Error(ANVIL_ERROR_UNSUPPORTED, "anvil-game's service " ANVIL_GAME_SERVICE " v1 is missing");
    }
    const Addr base = host.game().image_base;
    g_layout.manager = base + sym::gui_manager_store.manager;
    g_layout.window_vtable = base + sym::window_vtable.vtable;
    g_layout.box_vtable = base + sym::overlapping_box_vtable.vtable;
    // item_list_head_slot is slot list_slot of the list object's vtable
    g_layout.list_vtable =
        reinterpret_cast<Addr>(host.address(sym::item_list_head_slot)) - sym::overlapping_box_find_child.list_slot;
    g_destroy = host.function(sym::window_destroy_thunk);

    host.subscribe(ANVIL_GAME_EVENT_FRAME, [](const void* payload) {
        const auto* frame = static_cast<const AnvilGameFrame*>(payload);
        if (frame == nullptr || frame->size < offsetof(AnvilGameFrame, number) + sizeof frame->number) return;
        // As in popup_cleanup.cpp: the numbers seen here can jump, so count from the last check.
        static std::uint64_t last_check = 0;
        if (frame->number - last_check < kFramesPerCheck && frame->number >= last_check) return;
        last_check = frame->number;
        Check();
    });
}

}  // namespace artificer
