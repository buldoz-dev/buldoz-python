"""A minimal tfplugin6 provider used by test_goplugin.py (run as a subprocess).

argv[1] (optional): "6" (default) or a comma-separated list of versions it speaks.
TEST_PLUGIN_HANG=<seconds>: a thread that never ends keeps the process alive
after Shutdown; serve's exit_timeout is set to <seconds>.
TEST_PLUGIN_TRACE_LINES=<n>: n hclog JSON trace lines then one warning on stderr.
"""

import os
import sys
import threading
import time

from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2, tfplugin6_pb2_grpc
from buldoz_provider.goplugin import serve


class Provider(tfplugin6_pb2_grpc.ProviderServicer):
    def GetMetadata(self, request, context):  # noqa: N802
        return tfplugin6_pb2.GetMetadata.Response(
            server_capabilities=tfplugin6_pb2.ServerCapabilities(get_provider_schema_optional=True),
            resources=[tfplugin6_pb2.GetMetadata.ResourceMetadata(type_name="test_thing")],
        )

    def GetProviderSchema(self, request, context):  # noqa: N802
        return tfplugin6_pb2.GetProviderSchema.Response(
            provider=tfplugin6_pb2.Schema(version=1, block=tfplugin6_pb2.Schema.Block())
        )


def main() -> int:
    versions = tuple(int(v) for v in (sys.argv[1] if len(sys.argv) > 1 else "6").split(","))
    print("plugin starting", file=sys.stderr)
    trace_lines = int(os.environ.get("TEST_PLUGIN_TRACE_LINES") or 0)
    for n in range(trace_lines):  # hclog JSON, as Go providers log at trace whatever TF_LOG says
        print(f'{{"@level":"trace","@message":"noise {n}","@module":"provider"}}', file=sys.stderr)
    if trace_lines:
        print('{"@level":"warn","@message":"kept warning","@module":"provider"}', file=sys.stderr, flush=True)
    hang = os.environ.get("TEST_PLUGIN_HANG")
    if hang:
        threading.Thread(target=lambda: time.sleep(3600)).start()  # not a daemon: blocks exit
    return serve(lambda server: tfplugin6_pb2_grpc.add_ProviderServicer_to_server(Provider(), server),
                 versions=versions, exit_timeout=float(hang or 10))


if __name__ == "__main__":
    sys.exit(main())
