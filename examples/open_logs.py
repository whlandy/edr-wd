"""EDR workflow. Install edr-gui-automation and pass --target NAME."""
import argparse

# Review steps, selectors, assertions and cleanup before running.
WORKFLOW = {'schema': 'edr.desktop-golden-trace/v3',
 'status': 'ready',
 'name': 'open-logs',
 'sourceRecording': {'schema': 'edr.desktop-recording/v2',
                     'sha256': 'sha256:93f143fcc6c0215fbd3950bcf1d92ad53ae9b9afa06c8effe235c96c716d0412'},
 'catalog': {'version': '1.0.1',
             'digest': 'sha256:0ecbda1584b1baa0cf8ada2c38fc6c2037b7f2f8334c34b33f682a0ae9e28d07'},
 'environment': {'backend': 'windows_pywinauto',
                 'application': 'EDRClient.exe',
                 'target': 'target',
                 'profile': 'windows_hisec'},
 'entry': 'step-0001',
 'steps': {'step-0001': {'stepId': 'step-0001',
                         'actionId': 'gui.click',
                         'args': {},
                         'selector': {'window': {'processName': 'EDRClient.exe',
                                                 'titleRegex': '^Huawei\\ HiSec\\ Endpoint$'},
                                      'control': {'automationId': 'EdrMainWindow.baseWidget.pageWidget.mainPage.contentWidget.mainWidget.operationWidget.logCenterBtn',
                                                  'controlType': 'Button',
                                                  'name': 'Log Center',
                                                  'fingerprint': 'sha256:5a94b7b0eaa9bde1aab737c098885072f5e7af32dd509e4e82e04cfab2fc310a'},
                                      'visual': {'template': 'assets/sha256/36c12f2e199cf17e53379dfef03a5121dfdd1652b2774b4e40dfde118efb64f2.png',
                                                 'contextTemplate': 'assets/sha256/baee0def4bc3e9d7317fd3543a37ac481af0ea6dd1d776236bf220b40ed5d1f1.png',
                                                 'elementSha256': 'sha256:36c12f2e199cf17e53379dfef03a5121dfdd1652b2774b4e40dfde118efb64f2',
                                                 'contextSha256': 'sha256:baee0def4bc3e9d7317fd3543a37ac481af0ea6dd1d776236bf220b40ed5d1f1',
                                                 'contextOffset': [48, 48],
                                                 'relativePoint': [0.5, 0.5],
                                                 'redacted': True}},
                         'endSelector': None,
                         'verifiers': [{'type': 'window_open',
                                        'expected': {'exists': True,
                                                     'processName': 'EDRClient.exe',
                                                     'title': 'Log Center'},
                                        'timeoutSeconds': 5.0,
                                        'source': 'native_transition'}],
                         'required': True,
                         'status': 'ready',
                         'issues': [],
                         'next': None}},
 'cleanup': [],
 'entryWindow': {'schema': 'edr.entry-window-identity/v1',
                 'processName': 'EDRClient.exe',
                 'origin': 'already_open',
                 'titleRegex': '^Huawei\\ HiSec\\ Endpoint$'},
 'windowSequence': {'schema': 'edr.window-sequence/v1',
                    'windows': [{'id': 'W1',
                                 'identity': {'processName': 'EDRClient.exe',
                                              'rootAutomationId': 'EdrMainWindow',
                                              'titleRegex': '^Huawei\\ HiSec\\ Endpoint$'},
                                 'origin': 'already_open'}],
                    'steps': [{'stepId': 'step-0001', 'windowId': 'W1'}],
                    'cleanup': []}}
MODE = 'semantic_only'
ASSETS = {}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True)
    parser.add_argument("--config")
    parser.add_argument("--confirm-action", action="append", default=[])
    args = parser.parse_args()
    from core.recording.python_script import run_python
    return run_python(WORKFLOW, ASSETS, MODE, args.target, args.config, args.confirm_action)


if __name__ == "__main__":
    raise SystemExit(main())
