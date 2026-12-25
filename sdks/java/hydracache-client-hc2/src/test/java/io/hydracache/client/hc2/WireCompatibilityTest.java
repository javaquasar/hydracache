package io.hydracache.client.hc2;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.google.protobuf.DescriptorProtos.FileDescriptorProto;
import com.google.protobuf.Descriptors.FileDescriptor;
import com.google.protobuf.DynamicMessage;
import com.google.protobuf.InvalidProtocolBufferException;
import io.hydracache.client.hc2.internal.wire.ClientEnvelope;
import io.hydracache.client.hc2.internal.wire.HandshakeAck;
import io.hydracache.client.hc2.internal.wire.ServerEnvelope;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.junit.jupiter.api.Test;

final class WireCompatibilityTest {
  private record GenerationPair(byte[] old, byte[] current) {}

  private static Map<String, GenerationPair> vectors() throws IOException {
    Path fixture = Path.of("../../../crates/hydracache-client-plane-spike/tests/fixtures",
        "hc2_generations_5_6.tsv");
    Map<String, GenerationPair> cases = new LinkedHashMap<>();
    for (String line : Files.readAllLines(fixture)) {
      if (line.startsWith("#")) {
        continue;
      }
      String[] fields = line.split("\t");
      assertEquals(3, fields.length, line);
      HexFormat hex = HexFormat.of();
      GenerationPair duplicate = cases.put(fields[0],
          new GenerationPair(hex.parseHex(fields[1]), hex.parseHex(fields[2])));
      assertNull(duplicate, fields[0]);
    }
    return cases;
  }

  @Test
  void bothH18GenerationsRetainDataErrorEventAndSessionSemantics() throws Exception {
    Map<String, GenerationPair> cases = vectors();
    assertEquals(Set.of("handshake", "ack", "request", "response", "error", "event", "session"),
        cases.keySet());
    for (var entry : cases.entrySet()) {
      String name = entry.getKey();
      byte[] old = entry.getValue().old();
      byte[] current = entry.getValue().current();
      if (name.equals("handshake") || name.equals("request")) {
        ClientEnvelope legacy = ClientEnvelope.parseFrom(old);
        ClientEnvelope newest = ClientEnvelope.parseFrom(current);
        assertEquals(5, legacy.getGeneration(), name);
        assertEquals(6, newest.getGeneration(), name);
        var normalized = newest.toBuilder().setGeneration(5);
        if (name.equals("handshake")) {
          assertEquals(5, legacy.getHandshake().getGeneration());
          assertEquals(6, newest.getHandshake().getGeneration());
          normalized.getHandshakeBuilder().setGeneration(5);
        }
        assertEquals(legacy, normalized.build(), name);
        assertThrows(InvalidProtocolBufferException.class,
            () -> ClientEnvelope.parseFrom(Arrays.copyOf(old, old.length - 1)), name);
        assertThrows(InvalidProtocolBufferException.class,
            () -> ClientEnvelope.parseFrom(Arrays.copyOf(current, current.length - 1)), name);
      } else {
        ServerEnvelope legacy = ServerEnvelope.parseFrom(old);
        ServerEnvelope newest = ServerEnvelope.parseFrom(current);
        assertEquals(5, legacy.getGeneration(), name);
        assertEquals(6, newest.getGeneration(), name);
        var normalized = newest.toBuilder().setGeneration(5);
        if (name.equals("ack")) {
          assertEquals(5, legacy.getHandshake().getGeneration());
          assertEquals(6, newest.getHandshake().getGeneration());
          assertEquals(0, legacy.getHandshake().getMinimumGeneration());
          assertEquals(0, legacy.getHandshake().getPreferredGeneration());
          assertEquals(5, newest.getHandshake().getMinimumGeneration());
          assertEquals(6, newest.getHandshake().getPreferredGeneration());
          normalized.getHandshakeBuilder()
              .setGeneration(5).clearMinimumGeneration().clearPreferredGeneration();
        }
        assertEquals(legacy, normalized.build(), name);
        assertThrows(InvalidProtocolBufferException.class,
            () -> ServerEnvelope.parseFrom(Arrays.copyOf(old, old.length - 1)), name);
        assertThrows(InvalidProtocolBufferException.class,
            () -> ServerEnvelope.parseFrom(Arrays.copyOf(current, current.length - 1)), name);
      }
    }
  }

  @Test
  void legacyReaderRetainsUnknownPolicyAndEnvelopeFields() throws Exception {
    // H18 generation 5 (539d74e7) reserved HandshakeAck fields 6 through 15.
    FileDescriptorProto.Builder legacyFile = ServerEnvelope.getDescriptor().getFile()
        .toProto().toBuilder();
    for (var type : legacyFile.getMessageTypeBuilderList()) {
      if (type.getName().equals("HandshakeAck")) {
        type.removeField(7).removeField(6).removeField(5);
        type.getReservedRangeBuilder(0).setStart(6);
      }
    }
    FileDescriptor legacy = FileDescriptor.buildFrom(legacyFile.build(), new FileDescriptor[0]);
    var legacyEnvelope = legacy.findMessageTypeByName("ServerEnvelope");
    var legacyHandshake = legacy.findMessageTypeByName("HandshakeAck");
    assertNull(legacyHandshake.findFieldByName("preferred_generation"));

    byte[] current = vectors().get("ack").current();
    DynamicMessage parsed = DynamicMessage.parseFrom(legacyEnvelope, current);
    DynamicMessage ack = (DynamicMessage) parsed.getField(legacyEnvelope.findFieldByName("handshake"));
    assertEquals("k9-cluster", ack.getField(legacyHandshake.findFieldByName("cluster_id")));
    assertEquals(List.of(5L), ack.getUnknownFields().getField(6).getVarintList());
    assertEquals(List.of(6L), ack.getUnknownFields().getField(7).getVarintList());

    ServerEnvelope newest = ServerEnvelope.parseFrom(parsed.toByteArray());
    assertEquals(ServerEnvelope.parseFrom(current), newest);
    HandshakeAck downgrade = newest.getHandshake().toBuilder()
        .setGeneration(5).setNegotiatedGenerationDeprecated(true).build();
    byte[] payload = newest.toBuilder().setGeneration(5).setHandshake(downgrade)
        .build().toByteArray();
    byte[] extension = {(byte) 0xfa, 0x03, 0x03, 'n', 'e', 'w'};
    byte[] withExtension = Arrays.copyOf(payload, payload.length + extension.length);
    System.arraycopy(extension, 0, withExtension, payload.length, extension.length);
    ServerEnvelope relayed = ServerEnvelope.parseFrom(
        DynamicMessage.parseFrom(legacyEnvelope, withExtension).toByteArray());
    assertTrue(relayed.getHandshake().getNegotiatedGenerationDeprecated());
    assertFalse(relayed.getUnknownFields().getField(63).getLengthDelimitedList().isEmpty());
    assertEquals("new", relayed.getUnknownFields().getField(63).getLengthDelimitedList()
        .get(0).toStringUtf8());
  }
}
