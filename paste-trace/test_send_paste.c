// SPDX-License-Identifier: GPL-2.0-or-later
#include "fake-input-client.h"

#include <linux/input-event-codes.h>
#include <stdlib.h>
#include <string.h>

static struct org_kde_kwin_fake_input *keyboard;

static void global(void *data, struct wl_registry *registry, uint32_t name,
                   const char *interface, uint32_t version)
{
    if (strcmp(interface, "org_kde_kwin_fake_input") == 0 && version >= 5) {
        keyboard = wl_registry_bind(registry, name, &org_kde_kwin_fake_input_interface, 5);
    }
}

static void removed(void *data, struct wl_registry *registry, uint32_t name) {}

int main(int argc, char **argv)
{
    if (argc != 2 || argv[1][0] != '/') {
        return EXIT_FAILURE;
    }
    struct wl_display *display = wl_display_connect(argv[1]);
    if (!display) {
        return EXIT_FAILURE;
    }
    const struct wl_registry_listener events = {global, removed};
    struct wl_registry *registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &events, NULL);
    if (wl_display_roundtrip(display) < 0 || !keyboard) {
        wl_display_disconnect(display);
        return EXIT_FAILURE;
    }
    org_kde_kwin_fake_input_authenticate(keyboard, "dictation test", "private virtual compositor");
    org_kde_kwin_fake_input_keyboard_key(keyboard, KEY_LEFTCTRL, 1);
    org_kde_kwin_fake_input_keyboard_key(keyboard, KEY_V, 1);
    org_kde_kwin_fake_input_keyboard_key(keyboard, KEY_V, 0);
    org_kde_kwin_fake_input_keyboard_key(keyboard, KEY_LEFTCTRL, 0);
    const int ok = wl_display_roundtrip(display) >= 0;
    org_kde_kwin_fake_input_destroy(keyboard);
    wl_registry_destroy(registry);
    wl_display_disconnect(display);
    return ok ? EXIT_SUCCESS : EXIT_FAILURE;
}
