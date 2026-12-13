<?php
/**
 * Plugin Name: Hermes Conditional Writes
 * Description: Atomic compare-and-set ("conditional write") for post and page title/content over the WordPress REST API.
 * Version: 1.0.0
 * Requires PHP: 7.4
 * Requires at least: 5.7
 *
 * Protocol "hermes-cw", version 1
 * ===============================
 *
 * Discovery
 *   GET /wp-json/hermes-cw/v1/capabilities (needs edit_posts; anonymous callers get 401)
 *   -> {"protocol":"hermes-cw","version":1,"features":["if-match-sha256"],
 *       "plugin_sha256":"<sha256 of this file>"}
 *   A client must not write autonomously to a site that does not answer this.
 *
 * Precondition
 *   X-Hermes-If-Match: title=<64 lowercase hex>;content=<64 lowercase hex>
 *   Either field, or both, in any order. Each value is the sha256 of the RAW stored column,
 *   byte for byte: wp_posts.post_title / wp_posts.post_content, which is what
 *   GET ...?context=edit returns as title.raw / content.raw.
 *   Honoured on POST, PUT and PATCH to /wp/v2/posts/<id> and /wp/v2/pages/<id>.
 *   Send both fields: wp_update_post() rewrites every column, so an unguarded field can be
 *   silently reverted by a write that raced with someone else's change to it.
 *
 * Outcomes when the header is present
 *   400 hermes_bad_precondition          the header is malformed
 *   400 hermes_precondition_unsupported  well formed, but on a write this plugin cannot guard
 *   409 hermes_nested_precondition       a guarded write was started inside another one
 *   412 hermes_precondition_failed       a guarded field changed;
 *                                        data = {status, field, current_sha256, stage}
 *   503 hermes_lock_timeout              the per-post lock was not free within 10 seconds
 *   anything else                        core's own answer (200, 401, 403, 404, ...)
 *   Every response for which the precondition was evaluated, the 2xx and the 412 alike,
 *   carries "X-Hermes-CW: checked;v=1". A client that gets a 2xx without it must assume the
 *   write was unconditional (the plugin was not loaded).
 *
 * Why it is atomic
 *   1. rest_pre_dispatch: parse the header; skip to core if the user cannot edit the target;
 *      take MySQL GET_LOCK('hermes_cw_<blog_id>_<post_id>', 10); read the raw columns straight
 *      from $wpdb (no object cache); compare. Mismatch: release the lock, answer 412.
 *   2. wp_insert_post_empty_content (PHP_INT_MAX), which core applies inside wp_insert_post()
 *      immediately before it writes the row: re-read and compare again. Mismatch: return true,
 *      which aborts the update, and remember why.
 *   3. rest_request_after_callbacks and rest_post_dispatch: replace core's "empty_content"
 *      error with the 412, add X-Hermes-CW, release the lock. shutdown releases it as a last
 *      resort, and MySQL drops it anyway when the request's connection closes.
 *   Conditional writers to one post serialise on the lock, so two of them that share a
 *   precondition can never both succeed. Writers that do not send the header (wp-admin, other
 *   REST clients, WP-CLI, cron) do not take the lock; step 2 shrinks the window in which they
 *   can slip in to the few queries between the re-check and core's UPDATE statement.
 *
 * Without the header nothing changes: no lock, no extra query, no response change. The plugin
 * grants nothing: a caller who cannot edit the target is passed to core untouched and learns
 * nothing about the stored content.
 */

defined( 'ABSPATH' ) || exit;

final class Hermes_Conditional_Writes {

	const PROTOCOL      = 'hermes-cw';
	const VERSION       = 1;
	const HEADER        = 'x_hermes_if_match'; // WP_REST_Request's canonical form of X-Hermes-If-Match.
	const ACK_HEADER    = 'X-Hermes-CW';
	const ACK_VALUE     = 'checked;v=1';
	const LOCK_TIMEOUT  = 10;
	// Core matches routes case-insensitively, so this must too, or /wp/v2/Posts/1 would skip the guard.
	const ROUTE_PATTERN = '#^/wp/v2/(posts|pages)/(\d+)/?$#iD';

	/**
	 * The guarded write in progress: lock, post_id, expect, key, rechecked, failure.
	 *
	 * @var array|null
	 */
	private static $ctx = null;

	/**
	 * Request keys whose precondition was evaluated and still await X-Hermes-CW.
	 *
	 * @var array<string,bool>
	 */
	private static $checked = array();

	public static function boot() {
		add_action( 'rest_api_init', array( __CLASS__, 'register_routes' ) );
		// Last, so a plugin that answers the request itself wins and no lock is taken for nothing.
		add_filter( 'rest_pre_dispatch', array( __CLASS__, 'pre_dispatch' ), PHP_INT_MAX, 3 );
		add_filter( 'wp_insert_post_empty_content', array( __CLASS__, 'recheck_before_write' ), PHP_INT_MAX, 2 );
		// First, so every other filter already sees the 412 instead of core's "empty_content".
		add_filter( 'rest_request_after_callbacks', array( __CLASS__, 'after_callbacks' ), PHP_INT_MIN, 3 );
		// Last, so the acknowledgement lands on the final response object.
		add_filter( 'rest_post_dispatch', array( __CLASS__, 'post_dispatch' ), PHP_INT_MAX, 3 );
		add_action( 'shutdown', array( __CLASS__, 'release' ) );
	}

	public static function register_routes() {
		register_rest_route(
			'hermes-cw/v1',
			'/capabilities',
			array(
				'methods'             => WP_REST_Server::READABLE,
				'callback'            => array( __CLASS__, 'capabilities' ),
				'permission_callback' => static function () {
					return current_user_can( 'edit_posts' );
				},
			)
		);
	}

	public static function capabilities() {
		return rest_ensure_response(
			array(
				'protocol'      => self::PROTOCOL,
				'version'       => self::VERSION,
				'features'      => array( 'if-match-sha256' ),
				'plugin_sha256' => hash_file( 'sha256', __FILE__ ),
			)
		);
	}

	/**
	 * @param mixed           $result
	 * @param WP_REST_Server  $server
	 * @param WP_REST_Request $request
	 * @return mixed
	 */
	public static function pre_dispatch( $result, $server, $request ) {
		$out = self::guard( $result, $request );
		// Refuse with a response, never a WP_Error: /batch/v1 passes a WP_Error from this filter
		// unconverted to rest_post_dispatch, where callbacks typed for WP_REST_Response (core's
		// own included, as of WordPress 7.2) die with a fatal error.
		return ( $out !== $result && is_wp_error( $out ) ) ? rest_convert_error_to_response( $out ) : $out;
	}

	/**
	 * Runs the rest_pre_dispatch half of the protocol.
	 *
	 * @param mixed           $result
	 * @param WP_REST_Request $request
	 * @return mixed $result itself to let core continue, or a WP_Error refusal.
	 */
	private static function guard( $result, $request ) {
		$raw = $request->get_header( self::HEADER );
		if ( null === $raw || ! empty( $result ) ) {
			return $result; // No header: no behaviour change. Already answered: not ours to guard.
		}
		$method = strtoupper( $request->get_method() );
		if ( ! in_array( $method, array( 'POST', 'PUT', 'PATCH', 'DELETE' ), true ) ) {
			return $result; // Reads are never guarded.
		}

		$expect = self::parse( $raw );
		if ( null === $expect ) {
			return new WP_Error(
				'hermes_bad_precondition',
				'X-Hermes-If-Match must be "title=<sha256>", "content=<sha256>" or both joined by ";", each a 64 character lowercase hex digest.',
				array( 'status' => 400 )
			);
		}
		// Fail closed: a precondition that would be silently ignored is worse than a refusal.
		if ( 'DELETE' === $method || ! preg_match( self::ROUTE_PATTERN, (string) $request->get_route(), $m ) ) {
			return new WP_Error(
				'hermes_precondition_unsupported',
				'X-Hermes-If-Match is only honoured on POST, PUT and PATCH to /wp/v2/posts/<id> and /wp/v2/pages/<id>.',
				array( 'status' => 400 )
			);
		}
		if ( null !== self::$ctx ) {
			return new WP_Error(
				'hermes_nested_precondition',
				'A conditional write cannot be dispatched from inside another conditional write.',
				array( 'status' => 409 )
			);
		}

		$post_id   = (int) $m[2];
		$post_type = 'pages' === strtolower( $m[1] ) ? 'page' : 'post';

		// Not allowed (or no such post): core answers 401/403/404 exactly as it would without us.
		if ( ! current_user_can( 'edit_post', $post_id ) ) {
			return $result;
		}

		global $wpdb;
		if ( method_exists( $wpdb, 'send_reads_to_masters' ) ) {
			$wpdb->send_reads_to_masters(); // HyperDB / LudicrousDB: never compare against a replica.
		}
		$lock = sprintf( 'hermes_cw_%d_%d', get_current_blog_id(), $post_id );
		$got  = $wpdb->get_var( $wpdb->prepare( 'SELECT GET_LOCK(%s, %d)', $lock, self::LOCK_TIMEOUT ) );
		if ( '1' !== (string) $got ) {
			return new WP_Error(
				'hermes_lock_timeout',
				'Another conditional write to this post is still running; retry later.',
				array( 'status' => 503 )
			);
		}
		$key        = self::request_key( $request );
		self::$ctx  = array(
			'lock'      => $lock,
			'post_id'   => $post_id,
			'expect'    => $expect,
			'key'       => $key,
			'rechecked' => false,
			'failure'   => null,
		);

		$row = self::read_raw( $post_id );
		if ( null === $row || $row['post_type'] !== $post_type ) {
			self::release();
			return $result; // Core answers 404.
		}
		self::$checked[ $key ] = true;
		$failure               = self::compare( $expect, $row );
		if ( null !== $failure ) {
			self::release();
			return self::precondition_failed( $failure, 'pre_dispatch' );
		}
		return $result;
	}

	/**
	 * Applied by wp_insert_post() right before it writes the row.
	 *
	 * @param bool  $maybe_empty
	 * @param array $postarr
	 * @return bool
	 */
	public static function recheck_before_write( $maybe_empty, $postarr ) {
		$ctx = self::$ctx;
		if ( null === $ctx || ! is_array( $postarr ) || empty( $postarr['ID'] ) || (int) $postarr['ID'] !== $ctx['post_id'] ) {
			return $maybe_empty;
		}
		if ( null !== $ctx['failure'] ) {
			return true; // Already refused once in this request; keep refusing.
		}
		if ( $ctx['rechecked'] ) {
			return $maybe_empty; // Our own write passed; later writes in this request build on it.
		}
		self::$ctx['rechecked'] = true;

		$row     = self::read_raw( $ctx['post_id'] );
		$failure = null === $row
			? array( 'field' => (string) key( $ctx['expect'] ), 'current_sha256' => null )
			: self::compare( $ctx['expect'], $row );
		if ( null === $failure ) {
			return $maybe_empty;
		}
		self::$ctx['failure'] = $failure;
		return true; // Core aborts with "empty_content"; after_callbacks turns that into the 412.
	}

	/**
	 * @param mixed           $response
	 * @param array           $handler
	 * @param WP_REST_Request $request
	 * @return mixed
	 */
	public static function after_callbacks( $response, $handler, $request ) {
		if ( null === self::$ctx || self::request_key( $request ) !== self::$ctx['key'] ) {
			return $response;
		}
		return self::finish( $response );
	}

	/**
	 * @param WP_HTTP_Response $response
	 * @param WP_REST_Server   $server
	 * @param WP_REST_Request  $request
	 * @return WP_HTTP_Response
	 */
	public static function post_dispatch( $response, $server, $request ) {
		if ( null === self::$ctx && empty( self::$checked ) ) {
			return $response;
		}
		$key = self::request_key( $request );
		if ( null !== self::$ctx && $key === self::$ctx['key'] ) {
			// Only reached when rest_request_after_callbacks did not run for this request.
			$finished = self::finish( $response );
			$response = is_wp_error( $finished ) ? rest_convert_error_to_response( $finished ) : $finished;
		}
		if ( isset( self::$checked[ $key ] ) ) {
			unset( self::$checked[ $key ] );
			if ( is_wp_error( $response ) ) {
				$response = rest_convert_error_to_response( $response );
			}
			if ( $response instanceof WP_HTTP_Response ) {
				$response->header( self::ACK_HEADER, self::ACK_VALUE );
			}
		}
		return $response;
	}

	/**
	 * Releases the per-post lock of the guarded write in progress, if any.
	 */
	public static function release() {
		if ( null === self::$ctx ) {
			return;
		}
		global $wpdb;
		$lock      = self::$ctx['lock'];
		self::$ctx = null;
		$wpdb->get_var( $wpdb->prepare( 'SELECT RELEASE_LOCK(%s)', $lock ) );
	}

	/**
	 * @param mixed $response
	 * @return mixed
	 */
	private static function finish( $response ) {
		$failure = self::$ctx['failure'];
		self::release();
		return null === $failure ? $response : self::precondition_failed( $failure, 'pre_write' );
	}

	/**
	 * @param string $raw
	 * @return array<string,string>|null Field => expected sha256, or null when malformed.
	 */
	private static function parse( $raw ) {
		$expect = array();
		foreach ( explode( ';', (string) $raw ) as $part ) {
			if ( ! preg_match( '/^\s*(title|content)=([0-9a-f]{64})\s*$/D', $part, $m ) || isset( $expect[ $m[1] ] ) ) {
				return null;
			}
			$expect[ $m[1] ] = $m[2];
		}
		return $expect; // Never empty: explode() yields at least one part, and every part matched.
	}

	/**
	 * @param int $post_id
	 * @return array|null post_type, post_title, post_content exactly as stored.
	 */
	private static function read_raw( $post_id ) {
		global $wpdb;
		$row = $wpdb->get_row(
			$wpdb->prepare( "SELECT post_type, post_title, post_content FROM {$wpdb->posts} WHERE ID = %d", $post_id ),
			ARRAY_A
		);
		return is_array( $row ) ? $row : null;
	}

	/**
	 * @param array<string,string> $expect
	 * @param array                $row
	 * @return array|null The first mismatching field and its current hash, or null when all match.
	 */
	private static function compare( array $expect, array $row ) {
		foreach ( array( 'title' => 'post_title', 'content' => 'post_content' ) as $field => $column ) {
			if ( ! isset( $expect[ $field ] ) ) {
				continue;
			}
			$current = hash( 'sha256', (string) $row[ $column ] );
			if ( ! hash_equals( $expect[ $field ], $current ) ) {
				return array( 'field' => $field, 'current_sha256' => $current );
			}
		}
		return null;
	}

	/**
	 * @param array  $failure
	 * @param string $stage   "pre_dispatch" or "pre_write" (caught by the last-moment re-check).
	 * @return WP_Error
	 */
	private static function precondition_failed( array $failure, $stage ) {
		return new WP_Error(
			'hermes_precondition_failed',
			sprintf( 'Precondition failed: the stored %s no longer matches X-Hermes-If-Match.', $failure['field'] ),
			array(
				'status'         => 412,
				'field'          => $failure['field'],
				'current_sha256' => $failure['current_sha256'],
				'stage'          => $stage,
			)
		);
	}

	/**
	 * Identifies one request across rest_pre_dispatch, rest_request_after_callbacks and
	 * rest_post_dispatch, which in a /batch/v1 call receive different (cloned) request objects.
	 *
	 * @param WP_REST_Request $request
	 * @return string
	 */
	private static function request_key( $request ) {
		return strtoupper( $request->get_method() ) . ' '
			. strtolower( untrailingslashit( (string) $request->get_route() ) ) . ' '
			. (string) $request->get_header( self::HEADER );
	}
}

Hermes_Conditional_Writes::boot();
