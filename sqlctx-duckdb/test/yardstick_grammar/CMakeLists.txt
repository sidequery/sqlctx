cmake_minimum_required(VERSION 3.12)
project(yardstick_test_grammar)

# This is the real upstream test fixture, not Yardstick's measure runtime.
set(GRAMMAR_FIXTURE "$ENV{SQLCTX_YARDSTICK_FIXTURES}/test/extension/yardstick_test_grammar.cpp")
if(NOT EXISTS "${GRAMMAR_FIXTURE}")
    message(FATAL_ERROR "Set SQLCTX_YARDSTICK_FIXTURES to the verified upstream test checkout")
endif()
build_loadable_extension(yardstick_test_grammar "" "${GRAMMAR_FIXTURE}")
