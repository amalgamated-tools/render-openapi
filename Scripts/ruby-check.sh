#!/usr/bin/env bash
# Generates a Ruby client from openapi-ruby.json with openapi-generator, loads every file of it, and
# decodes the responses Scripts/ruby-spec.py exists for, so a spec change that breaks the Ruby
# client fails here rather than in a downstream Ruby SDK.
#
# Usage: Scripts/ruby-check.sh
# Needs Docker. Both images and the smoke test's gems are pinned below; nothing is installed on the
# host.
set -euo pipefail

cd "$(dirname "$0")/.."

# Each image is pinned to a digest and pulled from a public mirror, with Docker Hub as the fallback
# (see Scripts/pull-image.sh). Docker official images come from public.ecr.aws, which keeps its own
# copies. The generator isn't an official image, so it comes from mirror.gcr.io, Google's cache of
# Docker Hub. To update an image, change its tag and digest here.
source Scripts/pull-image.sh
GENERATOR_IMAGE=$(pull_image mirror.gcr.io/openapitools/openapi-generator-cli:v7.28.0@sha256:249e571fca62e542534772bbc20a9f9f76bccedd3632c865a9c12a0450cbfb30 \
  openapitools/openapi-generator-cli:v7.28.0@sha256:249e571fca62e542534772bbc20a9f9f76bccedd3632c865a9c12a0450cbfb30)
RUBY_IMAGE=$(pull_image public.ecr.aws/docker/library/ruby:3.4.13@sha256:c06fcd0ae2ea3125d5dd9f4456f6d09afecaa44fccef3c57ee1ac6912165232e \
  ruby:3.4.13@sha256:c06fcd0ae2ea3125d5dd9f4456f6d09afecaa44fccef3c57ee1ac6912165232e)
# The generated client's one runtime dependency, typhoeus, and its dependencies. Installed with
# --ignore-dependencies so a new release of any of them can't change what the check runs against.
RUBY_GEMS="ffi:1.17.4 ethon:0.19.2 typhoeus:1.8.0"

out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT

# The generator logs every file it writes; show its output only when it fails. Run as the calling
# user so the generated files can be removed afterwards.
if ! docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/spec:ro" -v "$out:/out" "$GENERATOR_IMAGE" \
  generate -i /spec/openapi-ruby.json -g ruby -o /out/client \
  --additional-properties=gemName=render_client,moduleName=RenderClient >"$out/generator.log" 2>&1; then
  tail -n 40 "$out/generator.log" >&2
  echo "openapi-generator couldn't generate a Ruby client from openapi-ruby.json." >&2
  exit 1
fi

# Requiring the gem loads every API and model file. Then decode a task run and a flow run with each
# form of `input`, which a oneOf made the client reject (see Scripts/ruby-spec.py).
cat >"$out/smoke.rb" <<'RUBY'
$LOAD_PATH.unshift '/client/lib'
require 'json'
require 'render_client'

# Ask the client which class an operation decodes into, since the generator's name for it depends
# on which other operations share the schema.
class ReturnTypeProbe < RenderClient::ApiClient
  attr_reader :return_type
  def call_api(_method, _path, opts = {})
    @return_type = opts[:return_type]
    [nil, 200, {}]
  end
end

def return_type(api_class, method, id)
  probe = ReturnTypeProbe.new
  api_class.new(probe).public_send(method, id)
  probe.return_type or raise "#{method} has no return type"
end

client = RenderClient::ApiClient.new
cases = {
  'task run' => [return_type(RenderClient::WorkflowTasksApi, :get_task_run, 'trn-1'),
                 { id: 'trn-1', taskId: 'tsk-1', status: 'completed', parentTaskRunId: '',
                   rootTaskRunId: 'trn-1', retries: 0, attempts: [] }],
  'flow run' => [return_type(RenderClient::WorkflowFlowsApi, :get_flow_run, 'frn-1'),
                 { id: 'frn-1', flowId: 'flw-1', status: 'succeeded', results: [],
                   attempts: [] }]
}
cases.each do |name, (type, fields)|
  [[7], { 'n' => 7 }].each do |input|
    body = JSON.parse(JSON.generate(fields.merge(input: input)), symbolize_names: true)
    run = client.send(:convert_to_type, body, type)
    decoded = JSON.parse(JSON.generate(run.input))
    raise "#{name} input #{input.inspect} decoded as #{decoded.inspect}" unless decoded == input
  end
end
RUBY

docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e GEM_HOME=/tmp/gems \
  -v "$out/client:/client:ro" -v "$out/smoke.rb:/smoke.rb:ro" "$RUBY_IMAGE" \
  sh -c "gem install --quiet --no-document --ignore-dependencies $RUBY_GEMS >/dev/null && ruby /smoke.rb"
echo "openapi-ruby.json generates a Ruby client that loads and decodes task and flow run input."
