package io.hydracache.client.hc2.internal;

import io.grpc.CallOptions;
import io.grpc.ClientCall;
import io.grpc.ManagedChannel;
import io.grpc.Metadata;
import io.grpc.MethodDescriptor;
import io.hydracache.client.hc2.HydraCacheClient;
import io.hydracache.client.hc2.HydraCacheClientConfig;
import io.hydracache.client.hc2.internal.wire.BatchResult;
import io.hydracache.client.hc2.internal.wire.ClientEnvelope;
import io.hydracache.client.hc2.internal.wire.ClientPlaneAlphaGrpc;
import io.hydracache.client.hc2.internal.wire.HandshakeAck;
import io.hydracache.client.hc2.internal.wire.InvocationRequest;
import io.hydracache.client.hc2.internal.wire.InvocationResponse;
import io.hydracache.client.hc2.internal.wire.MutationResult;
import io.hydracache.client.hc2.internal.wire.ServerEnvelope;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.TimeUnit;

/** Transport double that accepts legacy requests and records everything sent. */
public final class LegacyCasChannel extends ManagedChannel {
  private final List<InvocationRequest> sent = new ArrayList<>();
  private boolean closed;

  public HydraCacheClient connect(HydraCacheClientConfig config) {
    return GrpcHydraCacheClient.connect(config, () -> this);
  }

  public List<InvocationRequest> sent() { return List.copyOf(sent); }

  @Override
  public <ReqT, RespT> ClientCall<ReqT, RespT> newCall(
      MethodDescriptor<ReqT, RespT> method, CallOptions options) {
    return new ClientCall<>() {
      private Listener<RespT> listener;

      @Override public void start(Listener<RespT> listener, Metadata headers) {
        this.listener = listener;
      }

      @Override public void request(int count) {}
      @Override public void cancel(String reason, Throwable cause) {}
      @Override public void halfClose() {}

      @Override
      public void sendMessage(ReqT message) {
        ClientEnvelope request = ClientEnvelope.class.cast(message);
        var response = ServerEnvelope.newBuilder()
            .setGeneration(request.getGeneration())
            .setCorrelationId(request.getCorrelationId())
            .setConnectionGeneration(request.getConnectionGeneration());
        if (request.hasHandshake()) {
          response.setHandshake(HandshakeAck.newBuilder()
              .setGeneration(request.getGeneration())
              .setConnectionGeneration(request.getConnectionGeneration())
              .setClusterId("plan021")
              .addAllAccepted(request.getHandshake().getRequestedList()));
        } else {
          InvocationRequest invocation = request.getInvocation();
          sent.add(invocation);
          var applied = InvocationResponse.newBuilder()
              .setMutation(MutationResult.newBuilder().setApplied(true)).build();
          if (invocation.hasBatch()) {
            var batch = BatchResult.newBuilder();
            invocation.getBatch().getItemsList().forEach(ignored -> batch.addItems(applied));
            response.setInvocation(InvocationResponse.newBuilder().setBatch(batch));
          } else {
            response.setInvocation(applied);
          }
        }
        listener.onMessage(method.parseResponse(
            ClientPlaneAlphaGrpc.getOpenMethod().streamResponse(response.build())));
      }
    };
  }

  @Override public String authority() { return "localhost"; }
  @Override public ManagedChannel shutdown() { closed = true; return this; }
  @Override public boolean isShutdown() { return closed; }
  @Override public boolean isTerminated() { return closed; }
  @Override public ManagedChannel shutdownNow() { return shutdown(); }
  @Override public boolean awaitTermination(long timeout, TimeUnit unit) { return closed; }
}
