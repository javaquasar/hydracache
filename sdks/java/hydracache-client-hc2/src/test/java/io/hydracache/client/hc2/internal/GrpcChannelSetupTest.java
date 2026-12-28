package io.hydracache.client.hc2.internal;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.grpc.CallOptions;
import io.grpc.ClientCall;
import io.grpc.ForwardingClientCall.SimpleForwardingClientCall;
import io.grpc.ManagedChannel;
import io.grpc.Metadata;
import io.grpc.MethodDescriptor;
import io.hydracache.client.hc2.ErrorCode;
import io.hydracache.client.hc2.HydraCacheClientConfig;
import io.hydracache.client.hc2.HydraCacheException;
import io.hydracache.client.hc2.RetryAdvice;
import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.EnumSource;

final class GrpcChannelSetupTest {
  enum FailurePoint { NEW_CALL, START }

  @ParameterizedTest
  @EnumSource(FailurePoint.class)
  void closesChannelWhenStreamSetupThrows(FailurePoint point, @TempDir Path temp) throws Exception {
    Path credential = Files.writeString(temp.resolve("credential.pem"), "fixture");
    var config = HydraCacheClientConfig.builder()
        .endpoint(URI.create("https://localhost:19443"))
        .serverName("localhost")
        .trustCertificate(credential)
        .clientCertificate(credential)
        .clientPrivateKey(credential)
        .build();
    var channel = new FailingChannel(point);

    try {
      var error = assertThrows(HydraCacheException.class,
          () -> GrpcHydraCacheClient.connect(config, () -> channel));

      assertSame(channel.failure, error.getCause());
      assertEquals(ErrorCode.UNAVAILABLE, error.code());
      assertEquals(RetryAdvice.NEVER, error.retryAdvice());
      assertEquals(1, channel.forcedShutdowns, "shutdownNow");
      assertTrue(channel.isShutdown());
      assertTrue(channel.awaitTermination(1, TimeUnit.SECONDS));
      assertTrue(channel.isTerminated());
    } finally {
      channel.shutdown();
    }
  }

  private static final class FailingChannel extends ManagedChannel {
    private final LegacyCasChannel delegate = new LegacyCasChannel();
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final FailurePoint point;
    private final IllegalStateException failure = new IllegalStateException("stream setup failed");
    private int forcedShutdowns;

    FailingChannel(FailurePoint point) { this.point = point; }

    @Override
    public <ReqT, RespT> ClientCall<ReqT, RespT> newCall(
        MethodDescriptor<ReqT, RespT> method, CallOptions options) {
      worker.submit(() -> {});
      if (point == FailurePoint.NEW_CALL) throw failure;
      return new SimpleForwardingClientCall<>(delegate.newCall(method, options)) {
        @Override public void start(Listener<RespT> listener, Metadata headers) { throw failure; }
      };
    }

    @Override public String authority() { return delegate.authority(); }
    @Override public ManagedChannel shutdown() { worker.shutdown(); return this; }
    @Override public boolean isShutdown() { return worker.isShutdown(); }
    @Override public boolean isTerminated() { return worker.isTerminated(); }
    @Override public ManagedChannel shutdownNow() {
      forcedShutdowns++;
      worker.shutdownNow();
      return this;
    }
    @Override public boolean awaitTermination(long timeout, TimeUnit unit)
        throws InterruptedException {
      return worker.awaitTermination(timeout, unit);
    }
  }
}
