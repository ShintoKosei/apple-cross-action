project('smoke-vst3-plugin', 'objc', 'c',
  version: '1.0.0',
  meson_version: '>=1.3.0',
)

shared_module('SmokeVst3Plugin',
  'src/plugin_main.m',
  name_prefix: '',
  name_suffix: 'bundle',
  objc_args: ['-fobjc-arc', '-Wno-unused-command-line-argument'],
  link_args: ['-framework', 'CoreFoundation', '-framework', 'Foundation'],
  install: false,
)
