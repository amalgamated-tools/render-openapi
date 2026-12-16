#!/usr/bin/env bash
# Generates a Kotlin client from openapi-kotlin.json with openapi-generator, compiles it, and runs a
# smoke test against the edits Scripts/kotlin-spec.py makes, so a spec change that breaks the Kotlin
# client fails here rather than in a downstream Kotlin SDK.
#
# Usage: Scripts/kotlin-check.sh
# Needs Docker. Both images are pinned below; nothing else is installed on the host. Gradle fetches
# the client's dependencies from Maven Central.
set -euo pipefail

cd "$(dirname "$0")/.."

# Each image is pinned to a digest and pulled from a public mirror, with Docker Hub as the fallback
# (see Scripts/pull-image.sh). Docker official images come from public.ecr.aws, which keeps its own
# copies. The generator isn't an official image, so it comes from mirror.gcr.io, Google's cache of
# Docker Hub. To update an image, change its tag and digest here.
source Scripts/pull-image.sh
GENERATOR_IMAGE=$(pull_image mirror.gcr.io/openapitools/openapi-generator-cli:v7.28.0@sha256:249e571fca62e542534772bbc20a9f9f76bccedd3632c865a9c12a0450cbfb30 \
  openapitools/openapi-generator-cli:v7.28.0@sha256:249e571fca62e542534772bbc20a9f9f76bccedd3632c865a9c12a0450cbfb30)
GRADLE_IMAGE=$(pull_image public.ecr.aws/docker/library/gradle:8.14-jdk21@sha256:55ee218d766c282a5fd00e97183aa6a47f33aca36913185805564ceda4c3ce22 \
  gradle:8.14-jdk21@sha256:55ee218d766c282a5fd00e97183aa6a47f33aca36913185805564ceda4c3ce22)

out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT

# The generator logs every file it writes; show its output only when it fails. Run as the calling
# user so the generated files can be removed afterwards.
if ! docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/spec:ro" -v "$out:/out" "$GENERATOR_IMAGE" \
  generate -i /spec/openapi-kotlin.json -g kotlin -o /out/client \
  --additional-properties=packageName=com.render.client,enumUnknownDefaultCase=true >"$out/generator.log" 2>&1; then
  tail -n 40 "$out/generator.log" >&2
  echo "openapi-generator couldn't generate a Kotlin client from openapi-kotlin.json." >&2
  exit 1
fi

client=$out/client
mkdir -p "$client/src/main/kotlin/smoke"
printf "\napply plugin: 'application'\napplication { mainClass = 'smoke.SmokeKt' }\n" >>"$client/build.gradle"

# Responses are decoded with each operation's own return type, found by its name, so the test
# doesn't depend on what the generator calls the response classes. The service fixtures are shaped
# like responses Render sent the conformance harness, with made-up IDs.
cat >"$client/src/main/kotlin/smoke/Smoke.kt" <<'KOTLIN'
package smoke

import com.render.client.apis.SandboxesApi
import com.render.client.apis.ServicesApi
import com.render.client.apis.WorkflowTasksApi
import com.render.client.infrastructure.Serializer
import com.render.client.models.ServicePATCH
import com.render.client.models.ServicePATCHServiceDetails
import java.lang.reflect.Type

fun returnType(api: Class<*>, name: String): Type = api.methods.first { it.name == name }.genericReturnType

fun check(ok: Boolean, what: String) { if (!ok) throw IllegalStateException(what) }

// Follows Kotlin properties by name, so the test reads one decoded field, not the whole response.
fun field(value: Any?, vararg names: String): Any? = names.fold(value) { v, name ->
    v!!.javaClass.getMethod("get" + name.replaceFirstChar { it.uppercase() }).invoke(v)
}

fun main() {
    val moshi = Serializer.moshi

    // kotlin-spec.py edit 1: a task run's `input` is an array or an object. #18's patch: a run
    // that hasn't finished has `"results": null`.
    for (op in listOf("createTask", "getTaskRun")) {
        for (input in listOf("[7]", "{\"n\":7}")) {
            val body = """{"id":"trn-1","taskId":"tsk-1","status":"pending","input":$input,"parentTaskRunId":"",
                "rootTaskRunId":"trn-1","retries":0,"attempts":[{"attempt":0,"enqueuedAt":"2026-12-13T21:48:41Z","error":"","results":null,
                "startedAt":"2026-12-13T21:48:41Z","status":"pending","taskRunId":"trn-1"}],"results":null}"""
            val run = moshi.adapter<Any>(returnType(WorkflowTasksApi::class.java, op)).fromJson(body)
            check(run != null, "$op didn't decode a task run with input $input")
            val expected = moshi.adapter(Any::class.java).fromJson(input)
            check(field(run, "input") == expected, "$op decoded input $input as ${field(run, "input")}")
            check(field(run, "results") == null, "$op decoded null results as ${field(run, "results")}")
        }
    }

    // Edit 2: a sandbox's `plan` is an open enum, so it's a string that keeps whatever Render sends,
    // known or not. Shaped like the spec's own create-sandbox example.
    for ((plan, expected) in listOf("standard" to "standard", "plan_render_adds_later" to "plan_render_adds_later")) {
        val body = """{"id":"sbx-1","status":"running","plan":"$plan","networkPolicy":{"type":"deny-all"},"region":"oregon",
            "timeoutSeconds":7200,"idleTimeoutSeconds":900,"createdAt":"2026-04-01T18:30:00Z","terminatedAt":null}"""
        val sandbox = moshi.adapter<Any>(returnType(SandboxesApi::class.java, "retrieveSandbox")).fromJson(body)
        val decoded = field(sandbox, "plan")
        check(decoded == expected, "a sandbox with plan $plan decoded its plan as $decoded, not $expected")
    }

    // Edit 3: a static site has no `env`. enumUnknownDefaultCase also opens a closed enum, the web
    // service's `plan`.
    val services = """[
      {"cursor":"c1","service":{"autoDeploy":"no","autoDeployTrigger":"off","branch":"main","createdAt":"2026-12-13T01:47:57Z",
        "dashboardUrl":"https://dashboard.render.com/static/srv-1","id":"srv-1","name":"site","notifyOnFail":"default",
        "ownerId":"tea-1","repo":"https://github.com/example/site","rootDir":"","slug":"site","suspended":"not_suspended",
        "suspenders":[],"type":"static_site","updatedAt":"2026-12-13T01:48:44Z",
        "serviceDetails":{"buildCommand":"make","buildPlan":"starter","ipAllowList":[],"previews":{"generation":"off"},
          "publishPath":"public","pullRequestPreviewsEnabled":"no","renderSubdomainPolicy":"enabled","url":"https://site.onrender.com"}}},
      {"cursor":"c2","service":{"autoDeploy":"yes","autoDeployTrigger":"commit","branch":"main","createdAt":"2026-12-08T00:12:24Z",
        "dashboardUrl":"https://dashboard.render.com/web/srv-2","id":"srv-2","name":"web","notifyOnFail":"default",
        "ownerId":"tea-1","repo":"https://github.com/example/web","rootDir":"","slug":"web","suspended":"not_suspended",
        "suspenders":[],"type":"web_service","updatedAt":"2026-12-12T04:43:49Z",
        "serviceDetails":{"buildPlan":"starter","env":"go","envSpecificDetails":{"buildCommand":"go build","startCommand":"./web"},
          "healthCheckPath":"","ipAllowList":[],"numInstances":1,"openPorts":[],"plan":"plan_render_adds_later",
          "previews":{"generation":"off"},"pullRequestPreviewsEnabled":"no","region":"oregon","renderSubdomainPolicy":"enabled",
          "runtime":"go","sshAddress":"srv-2@ssh.oregon.render.com","url":"https://web.onrender.com"}}}]"""
    val decoded = moshi.adapter<Any>(returnType(ServicesApi::class.java, "listServices")).fromJson(services)
    check(decoded is List<*> && decoded.size == 2, "listServices didn't decode a static site and a web service")
    val webPlan = field((decoded as List<*>)[1], "service", "serviceDetails", "plan", "value")
    check(webPlan == "unknown_default_open_api", "a web service's unknown plan decoded as $webPlan")

    // Edits 3 and 4: an update sends only the fields the caller set, not another type's or a default.
    val patch = moshi.adapter(ServicePATCH::class.java).toJson(ServicePATCH(serviceDetails = ServicePATCHServiceDetails()))
    check(patch == """{"serviceDetails":{}}""", "an empty update serialized as $patch")

    println("ok")
}
KOTLIN

# GRADLE_USER_HOME on a named volume keeps downloaded dependencies between local runs. Gradle runs
# as root in the image, so hand the build output back to the calling user for the cleanup trap.
if ! docker run --rm -v render-openapi-gradle:/home/gradle/.gradle -v "$client:/client" -w /client "$GRADLE_IMAGE" \
  sh -c "gradle --quiet --no-daemon run; status=\$?; chown -R $(id -u):$(id -g) /client; exit \$status" \
  >"$out/gradle.log" 2>&1; then
  grep -v '^w: ' "$out/gradle.log" | tail -n 40 >&2
  echo "The Kotlin client from openapi-kotlin.json didn't compile, or its smoke test failed." >&2
  exit 1
fi
echo "openapi-kotlin.json generates a Kotlin client that compiles, decodes and serializes as expected."
