//! Exercise the library as linked by MyMedia, without the provider test transport.
#![cfg(feature = "peer-only")]

use mymedia_subscriptions::network::{client, fetch, send};
use std::{io::ErrorKind, net::TcpListener};

#[test]
fn host_cannot_use_the_provider_transport() {
    let denied = "请通过订阅查询服务访问来源";
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let url = format!("http://{}/service/search", listener.local_addr().unwrap());
    assert_eq!(send(client().get(&url)).unwrap_err(), denied);
    assert_eq!(fetch(&url).unwrap_err(), denied);
    assert_eq!(listener.accept().unwrap_err().kind(), ErrorKind::WouldBlock);
}
