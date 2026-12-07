cmake_minimum_required(VERSION 3.20)
project(dictation-paste-trace LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_AUTOMOC ON)
set(QT_DEFAULT_MAJOR_VERSION 6)
set(QT_MAJOR_VERSION 6)
find_package(ECM REQUIRED NO_MODULE)
set(CMAKE_MODULE_PATH ${ECM_MODULE_PATH})
include(KDEInstallDirs6)
include(KDECMakeSettings)
include(CTest)
set(CMAKE_LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/plugins")
find_package(Qt6 6.10 REQUIRED COMPONENTS Core Gui Widgets)
find_package(KF6CoreAddons REQUIRED)
find_package(KWin 6.8 REQUIRED COMPONENTS kwin)
find_package(PkgConfig REQUIRED)
pkg_check_modules(Wayland REQUIRED IMPORTED_TARGET wayland-server xcb)
pkg_check_modules(XRecord REQUIRED IMPORTED_TARGET x11 xtst xcb xcb-res)

kcoreaddons_add_plugin(dictation-paste-trace
    SOURCES paste_trace.cpp
    INSTALL_NAMESPACE "kwin/effects/plugins")
set_property(TARGET dictation-paste-trace APPEND PROPERTY AUTOMOC_MACRO_NAMES KWIN_EFFECT_FACTORY_ENABLED)
target_compile_definitions(dictation-paste-trace PRIVATE TRACE_LIBEXEC="${KDE_INSTALL_FULL_LIBEXECDIR}")
target_link_libraries(dictation-paste-trace PRIVATE KWin::kwin PkgConfig::Wayland)

add_executable(dictation-paste-trace-x11 x11_main.cpp x11_requests.cpp)
target_link_libraries(dictation-paste-trace-x11 PRIVATE Qt6::Core PkgConfig::XRecord)
install(TARGETS dictation-paste-trace-x11 DESTINATION ${KDE_INSTALL_LIBEXECDIR})

if(BUILD_TESTING)
    add_executable(pipe-completion-test test_pipe_completion.cpp)
    add_test(NAME clipboard-pipe-completion COMMAND pipe-completion-test)
    pkg_check_modules(WaylandClient IMPORTED_TARGET wayland-client)
    find_program(WaylandScanner wayland-scanner)
    find_package(PlasmaWaylandProtocols QUIET)
    find_file(FakeInputProtocol fake-input.xml HINTS "${PLASMA_WAYLAND_PROTOCOLS_DIR}")
    if(WaylandClient_FOUND AND WaylandScanner AND FakeInputProtocol)
        add_custom_command(OUTPUT fake-input-client.h fake-input-protocol.c
            COMMAND "${WaylandScanner}" client-header "${FakeInputProtocol}" fake-input-client.h
            COMMAND "${WaylandScanner}" private-code "${FakeInputProtocol}" fake-input-protocol.c
            DEPENDS "${FakeInputProtocol}")
        add_executable(test-send-paste test_send_paste.c fake-input-client.h fake-input-protocol.c)
        target_include_directories(test-send-paste PRIVATE "${CMAKE_CURRENT_BINARY_DIR}")
        target_link_libraries(test-send-paste PRIVATE PkgConfig::WaylandClient)
    endif()
endif()
