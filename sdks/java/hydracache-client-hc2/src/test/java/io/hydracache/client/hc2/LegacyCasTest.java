package io.hydracache.client.hc2;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.google.protobuf.ByteString;
import io.hydracache.client.hc2.internal.LegacyCasChannel;
import io.hydracache.client.hc2.internal.wire.BatchItem;
import io.hydracache.client.hc2.internal.wire.BatchRequest;
import io.hydracache.client.hc2.internal.wire.CompareAndSetRequest;
import io.hydracache.client.hc2.internal.wire.InvocationRequest;
import io.hydracache.client.hc2.internal.wire.PutRequest;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

final class LegacyCasTest {
  private static final RequestOptions OPTIONS = new RequestOptions(
      Duration.ofSeconds(2), bytes("legacy-cas"));

  @Test
  void plan021RejectsPositiveDurationBeforeSend(@TempDir Path temp) throws Exception {
    var sentCounts = new ArrayList<Integer>();
    var sentRequests = new ArrayList<List<InvocationRequest>>();
    var errors = new ArrayList<Throwable>();
    Path credential = Files.writeString(temp.resolve("credential.pem"), "fixture");
    var config = HydraCacheClientConfig.builder()
        .endpoint(URI.create("https://localhost:19443"))
        .serverName("localhost")
        .trustCertificate(credential)
        .clientCertificate(credential)
        .clientPrivateKey(credential)
        .build();
    for (boolean recovering : new boolean[] {false, true}) {
      var channel = new LegacyCasChannel();
      try (HydraCacheClient client = recovering
          ? RecoveringHydraCacheClient.connect(
              List.of(new ReconnectEndpoint("plan021", config)),
              ReconnectPolicy.defaults(), InvocationRetryPolicy.defaults(), channel::connect)
          : channel.connect(config)) {
        byte[] key = bytes("k");
        byte[] value = bytes("A");
        byte[] replacement = bytes("B");
        assertTrue(client.put(key, value, Duration.ofMillis(1000), OPTIONS).join().applied());
        for (Duration ttl : List.of(
            Duration.ofNanos(1), Duration.ofMillis(1), Duration.ofNanos(1_000_001))) {
          errors.add(failure(client.compareAndSet(key, value, replacement, ttl, OPTIONS)));
          errors.add(failure(client.batch(batch(key, value, replacement, ttl), OPTIONS)));
          errors.add(failure(client.batchOutcomes(batch(key, value, replacement, ttl), OPTIONS)));
        }
        for (Duration invalid : List.of(Duration.ofNanos(-1), Duration.ofDays(3651))) {
          invalidDuration(recovering,
              () -> client.compareAndSet(key, value, replacement, invalid, OPTIONS));
          assertThrows(IllegalArgumentException.class, () -> batch(key, value, replacement, invalid));
        }
        for (Duration zero : new Duration[] {null, Duration.ZERO}) {
          assertTrue(client.compareAndSet(key, value, replacement, zero, OPTIONS).join().applied());
          var items = client.batch(batch(key, value, replacement, zero), OPTIONS).join();
          assertEquals(2, items.size());
          assertTrue(items.stream().allMatch(item -> item.mutation().orElseThrow().applied()));
        }
      }
      var sent = channel.sent();
      sentCounts.add(sent.size());
      sentRequests.add(sent);
      assertEquals(1_000, sent.get(0).getPut().getTtlMs());
    }
    System.out.println("legacy CAS sends (ordinary, recovering): " + sentCounts);
    System.out.println("positive TTL errors (single, Batch, Batch outcomes): " + errors);
    assertEquals(List.of(5, 5), sentCounts, "only the ordinary PUT and four zero CAS calls may be sent");
    var cas = CompareAndSetRequest.newBuilder()
        .setKey(ByteString.copyFromUtf8("k"))
        .setExpected(ByteString.copyFromUtf8("A"))
        .setReplacement(ByteString.copyFromUtf8("B"))
        .setTtlMs(0)
        .build();
    var mixed = BatchRequest.newBuilder()
        .addItems(BatchItem.newBuilder().setItemId(1).setPut(PutRequest.newBuilder()
            .setKey(ByteString.copyFromUtf8("first"))
            .setValue(ByteString.copyFromUtf8("X"))
            .setTtlMs(2)))
        .addItems(BatchItem.newBuilder().setItemId(2).setCompareAndSet(cas))
        .build();
    for (var sent : sentRequests) {
      assertEquals(cas, sent.get(1).getCompareAndSet(), "CAS with null TTL");
      assertEquals(mixed, sent.get(2).getBatch(), "Batch with null CAS TTL");
      assertEquals(cas, sent.get(3).getCompareAndSet(), "CAS with zero TTL");
      assertEquals(mixed, sent.get(4).getBatch(), "Batch with zero CAS TTL");
    }
    assertEquals(18, errors.size());
    for (Throwable failure : errors) {
      var rejection = assertInstanceOf(HydraCacheException.class, failure);
      assertEquals(ErrorCode.UNSUPPORTED, rejection.code());
      assertEquals(RetryAdvice.NEVER, rejection.retryAdvice());
    }
  }

  private static List<BatchOperation> batch(
      byte[] key, byte[] expected, byte[] replacement, Duration ttl) {
    return List.of(
        new BatchOperation.Put(bytes("first"), bytes("X"), Duration.ofMillis(2)),
        new BatchOperation.CompareAndSet(key, expected, replacement, ttl));
  }

  private static Throwable failure(CompletableFuture<?> request) {
    return request.handle((value, error) -> error instanceof CompletionException
        ? error.getCause() : error).join();
  }

  private static void invalidDuration(boolean recovering,
      java.util.function.Supplier<CompletableFuture<?>> operation) {
    if (recovering) {
      assertInstanceOf(IllegalArgumentException.class, failure(operation.get()));
    } else {
      assertThrows(IllegalArgumentException.class, operation::get);
    }
  }

  private static byte[] bytes(String value) {
    return value.getBytes(StandardCharsets.UTF_8);
  }
}
