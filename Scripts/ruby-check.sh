#!/usr/bin/env bash
# Generates a Ruby client from openapi-ruby.json with openapi-generator, loads every file of it, and
# decodes the responses Scripts/ruby-spec.py exists for, so a spec change that breaks the Ruby
# client fails here rather than in a downstream Ruby SDK.
#
# Usage: Scripts/ruby-check.sh
# Needs Docker. Both images are pinned below; nothing else is installed on the host.
set -euo pipefail

cd "$(dirname "$0")/.."

GENERATOR_IMAGE=openapitools/openapi-generator-cli:v7.28.0
RUBY_IMAGE=ruby:3.4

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

# Requiring the gem loads every API and model file. Then decode a task run with each form of
# `input`, which a oneOf made the client reject (see Scripts/ruby-spec.py).
cat >"$out/smoke.rb" <<'RUBY'
$LOAD_PATH.unshift '/client/lib'
require 'json'
require 'render_client'

# Ask the client which class GET /task-runs/{taskRunId} decodes into, since the generator's name
# for it depends on which other operations share the schema.
class ReturnTypeProbe < RenderClient::ApiClient
  attr_reader :return_type
  def call_api(_method, _path, opts = {})
    @return_type = opts[:return_type]
    [nil, 200, {}]
  end
end
probe = ReturnTypeProbe.new
RenderClient::WorkflowTasksApi.new(probe).get_task_run('trn-1')
raise 'get_task_run has no return type' unless probe.return_type

client = RenderClient::ApiClient.new
[[7], { 'n' => 7 }].each do |input|
  body = { id: 'trn-1', taskId: 'tsk-1', status: 'completed', input: input,
           parentTaskRunId: '', rootTaskRunId: 'trn-1', retries: 0, attempts: [] }
  run = client.send(:convert_to_type, JSON.parse(JSON.generate(body), symbolize_names: true),
                    probe.return_type)
  decoded = JSON.parse(JSON.generate(run.input))
  raise "task run input #{input.inspect} decoded as #{decoded.inspect}" unless decoded == input
end
RUBY

docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e GEM_HOME=/tmp/gems \
  -v "$out/client:/client:ro" -v "$out/smoke.rb:/smoke.rb:ro" "$RUBY_IMAGE" \
  sh -c 'gem install --quiet --no-document typhoeus >/dev/null && ruby /smoke.rb'
echo "openapi-ruby.json generates a Ruby client that loads and decodes task run input."
