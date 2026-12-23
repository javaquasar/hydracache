use std::{
    future::Future,
    io,
    net::{SocketAddr, TcpListener},
    pin::Pin,
    sync::Arc,
};

use axum::{Extension, Router};
use axum_server::{
    accept::{Accept, NoDelayAcceptor},
    tls_rustls::{RustlsAcceptor, RustlsConfig},
};
use rustls::{
    client::{
        danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier},
        Resumption, WebPkiServerVerifier,
    },
    pki_types::{pem::PemObject, CertificateDer, PrivateKeyDer, ServerName, UnixTime},
    server::WebPkiClientVerifier,
    CertificateError, ClientConfig, DigitallySignedStruct, RootCertStore, ServerConfig,
    SignatureScheme,
};
use sha2::{Digest, Sha256};
use tokio::{net::TcpStream, sync::watch, task::JoinHandle};
use tokio_rustls::server::TlsStream;

use super::{routes, Member, RttEndpoint, RttError, TlsMaterial};

pub(super) struct Identity {
    roots: Arc<RootCertStore>,
    certificates: Vec<CertificateDer<'static>>,
    key: PrivateKeyDer<'static>,
}

impl Identity {
    pub(super) fn load(material: TlsMaterial, local: &Member) -> Result<Self, RttError> {
        let authorities = std::fs::read(material.ca_path)?;
        let certificate_pem = std::fs::read(material.cert_path)?;
        let mut roots = RootCertStore::empty();
        for cert in CertificateDer::pem_slice_iter(&authorities) {
            roots
                .add(cert.map_err(|_| RttError::Tls("invalid CA PEM"))?)
                .map_err(|_| RttError::Tls("invalid CA certificate"))?;
        }
        if roots.is_empty() {
            return Err(RttError::Tls("empty CA bundle"));
        }
        let certificates = CertificateDer::pem_slice_iter(&certificate_pem)
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| RttError::Tls("invalid member certificate PEM"))?;
        let leaf = certificates
            .first()
            .ok_or(RttError::Tls("missing TLS leaf"))?;
        if fingerprint(leaf) != local.leaf_sha256 {
            return Err(RttError::Tls("local TLS leaf differs from registered pin"));
        }
        let key = PrivateKeyDer::from_pem_file(material.key_path)
            .map_err(|_| RttError::Tls("invalid member key PEM"))?;
        Ok(Self {
            roots: Arc::new(roots),
            certificates,
            key,
        })
    }

    pub(super) fn server(&self) -> Result<Arc<ServerConfig>, RttError> {
        let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
        // Existing cluster routes keep their normal access policy. R9 requires
        // a peer certificate itself after the handshake has verified it.
        let verifier =
            WebPkiClientVerifier::builder_with_provider(self.roots.clone(), provider.clone())
                .allow_unauthenticated()
                .build()
                .map_err(|_| RttError::Tls("could not initialize client certificate verifier"))?;
        let mut config = ServerConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .map_err(|_| RttError::Tls("unsupported server TLS protocol versions"))?
            .with_client_cert_verifier(verifier)
            .with_single_cert(self.certificates.clone(), self.key.clone_key())
            .map_err(|_| RttError::Tls("server certificate and key do not match"))?;
        config.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec()];
        config.send_tls13_tickets = 0;
        Ok(Arc::new(config))
    }

    pub(super) fn client(&self, peer: &Member) -> Result<reqwest::Client, RttError> {
        let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
        let verifier =
            WebPkiServerVerifier::builder_with_provider(self.roots.clone(), provider.clone())
                .build()
                .map_err(|_| RttError::Tls("could not initialize server certificate verifier"))?;
        let verifier = PinnedLeaf {
            verifier,
            expected: peer.leaf_sha256,
        };
        let mut config = ClientConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .map_err(|_| RttError::Tls("unsupported client TLS protocol versions"))?
            .dangerous()
            .with_custom_certificate_verifier(Arc::new(verifier))
            .with_client_auth_cert(self.certificates.clone(), self.key.clone_key())
            .map_err(|_| RttError::Tls("client certificate and key do not match"))?;
        config.resumption = Resumption::disabled();
        Ok(reqwest::Client::builder()
            .https_only(true)
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .resolve(&peer.tls_name, peer.address)
            .tls_backend_preconfigured(config)
            .build()?)
    }
}

pub(super) fn fingerprint(leaf: &CertificateDer<'_>) -> [u8; 32] {
    Sha256::digest(leaf.as_ref()).into()
}

#[derive(Debug)]
struct PinnedLeaf {
    verifier: Arc<WebPkiServerVerifier>,
    expected: [u8; 32],
}

impl ServerCertVerifier for PinnedLeaf {
    fn verify_server_cert(
        &self,
        leaf: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        server_name: &ServerName<'_>,
        ocsp_response: &[u8],
        now: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        if fingerprint(leaf) != self.expected {
            return Err(CertificateError::ApplicationVerificationFailure.into());
        }
        self.verifier
            .verify_server_cert(leaf, intermediates, server_name, ocsp_response, now)
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        self.verifier.verify_tls12_signature(message, cert, dss)
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        self.verifier.verify_tls13_signature(message, cert, dss)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.verifier.supported_verify_schemes()
    }
}

#[derive(Clone, Copy)]
pub(super) struct PeerLeaf(pub(super) Option<[u8; 32]>);

#[derive(Clone)]
struct PeerLeafAcceptor(RustlsAcceptor<NoDelayAcceptor>);

impl Accept<TcpStream, Router> for PeerLeafAcceptor {
    type Stream = TlsStream<TcpStream>;
    type Service = Router;
    type Future = Pin<Box<dyn Future<Output = io::Result<(Self::Stream, Router)>> + Send>>;

    fn accept(&self, stream: TcpStream, service: Router) -> Self::Future {
        let accepted = self.0.accept(stream, service);
        Box::pin(async move {
            let (stream, service) = accepted.await?;
            let peer = stream
                .get_ref()
                .1
                .peer_certificates()
                .and_then(|chain| chain.first())
                .map(fingerprint);
            Ok((stream, service.layer(Extension(PeerLeaf(peer)))))
        })
    }
}

pub(super) fn serve(
    endpoint: RttEndpoint,
    listener: TcpListener,
    base_routes: Router,
    mut shutdown: watch::Receiver<bool>,
    handle: axum_server::Handle<SocketAddr>,
    #[cfg(target_os = "linux")]
    first_pending: Option<tokio::sync::oneshot::Sender<Option<String>>>,
) -> io::Result<JoinHandle<io::Result<()>>> {
    if listener.local_addr()? != endpoint.inner.local().address {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "R9 cluster listener address differs",
        ));
    }
    let tls = RustlsConfig::from_config(endpoint.inner.server_tls.clone());
    let acceptor = PeerLeafAcceptor(RustlsAcceptor::new(tls).acceptor(NoDelayAcceptor::new()));
    let server = axum_server::from_tcp(listener)?
        .acceptor(acceptor)
        .handle(handle.clone());
    let routes = base_routes
        .merge(routes(endpoint.clone()))
        .into_make_service();
    Ok(tokio::spawn(async move {
        let serving = server.serve(routes);
        #[cfg(target_os = "linux")]
        let serving = crate::od7_s2::serve(
            serving,
            first_pending.map(|sender| (sender, Some(endpoint.registration_sha256().to_owned()))),
        );
        tokio::pin!(serving);
        let result = tokio::select! {
            result = &mut serving => result,
            () = async { let _ = shutdown.wait_for(|requested| *requested).await; } => {
                endpoint.disable();
                handle.graceful_shutdown(None);
                serving.await
            }
        };
        endpoint.disable();
        result
    }))
}
