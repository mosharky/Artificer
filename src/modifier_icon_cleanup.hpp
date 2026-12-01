#pragma once

#include <anvil/anvil.hpp>

namespace artificer {

// Destroys the province modifier icons the province view has dropped from its
// list but kept, hidden (modifier_icon_cleanup.cpp). Call from Plugin::load;
// throws anvil::Error on failure.
void StartModifierIconCleanup(const anvil::Host& host);

}  // namespace artificer
