# Loaded with `rspec --require` (run-app.sh, rspec_resume.py, retry.py).
#
# spec/helpers.rb starts its own PostgreSQL with initdb and pg_ctl; this points
# the suite at the YugabyteDB server run-app.sh started instead, as the ruby-pg
# baseline workbook was produced. The 'read-only' server of the
# target_session_attrs specs is a second single-node YugabyteDB this file
# starts and stops (YbReadOnlyServer); the 'stopping' one is not supported
# (RPG-16).
#
# It also writes each finished example as one JSON line to RSPEC_EXAMPLES_OUT
# as soon as it finishes, so a run that crashes or is killed still reports
# what it ran, and the running example's id to RSPEC_CURRENT_EXAMPLE for
# rspec_resume.py.
#
# RSPEC_SKIP_IDS names a file of test_ids (`<spec file>::<full description>`,
# one per line): those examples are excluded. The match is on the whole
# string, so a description cannot pull in another that contains it.
require 'fileutils'
require 'json'
require 'set'
require 'tmpdir'
require File.expand_path('spec/helpers', Dir.pwd)

module YbExternalServer
  def initialize(name, port: 54321, postgresql_conf: '')
    if name == 'read-only'
      extend YbReadOnlyServer
      return start_read_only(port, postgresql_conf)
    end
    raise "external server mode supports only the main 'specs' and 'read-only' servers, not #{name}" unless name == 'specs'
    @name = name
    @port = port
    @test_dir = TEST_DIRECTORY + "tmp_test_#{name}"
    @test_dir.mkpath
    @logfile = @test_dir + 'setup.log'
    @conninfo = "host=localhost port=#{@port} dbname=test"
    # YSQL's unix socket directory, /tmp/.yb.<ip>:<port>. The specs put it in
    # a URI escaping only '/', so run-app.sh gives them a link without ':'.
    @unix_socket = ENV['RSPEC_UNIX_SOCKET'] || "/tmp/.yb.127.0.0.1:#{@port}"
  end

  def create_test_db
    ysqlsh = File.join(ENV.fetch('YUGABYTE_HOME_DIRECTORY'), 'bin', 'ysqlsh')
    ['DROP DATABASE IF EXISTS test', 'CREATE DATABASE test'].each do |sql|
      system(ysqlsh, '-h', '127.0.0.1', '-p', @port.to_s, '-U', 'yugabyte', '-d', 'yugabyte',
             '-v', 'ON_ERROR_STOP=1', '-c', sql) or raise "ysqlsh failed: #{sql}"
    end
  end

  # 1.7.1 specs take the CA path from the server (c24c9dc); run-app.sh writes
  # it here, relative to the ruby-pg checkout rspec runs in.
  def ca_file
    File.expand_path('tmp_test_specs/data/ruby-pg-ca-cert')
  end

  def teardown; end
end

# A second YugabyteDB cluster (one yb-master, one yb-tserver) whose YSQL
# listens on 127.0.0.1:<port> with the spec's postgresql_conf
# (default_transaction_read_only=on) as ysql_pg_conf_csv. Its RPC and web
# servers bind RO_HOST, so none of its ports collide with the main server's
# on 127.0.0.1. It runs only between the spec's before(:all) and teardown:
# "tries to connect to localhost with IPv6 and IPv4" needs nothing on port+1.
module YbReadOnlyServer
  RO_HOST = '127.0.0.250'

  def start_read_only(port, postgresql_conf)
    yb = ENV.fetch('YUGABYTE_HOME_DIRECTORY')
    @name = 'read-only'
    @port = port
    @conninfo = "host=localhost port=#{@port} dbname=postgres"
    # run-app.sh and tear-down.sh kill whatever is left under RUBY_PG_RO_DIR.
    @ro_dir = File.join(ENV['RUBY_PG_RO_DIR'] || Dir.mktmpdir('ruby-pg-ro'), "#{port}-#{Process.pid}")
    FileUtils.rm_rf(@ro_dir)
    # YSQL's socket directory is <tmp_dir>/.yb.<ip>:<port>; a tmp_dir over 60
    # characters YB ignores, so it is not under RUBY_PG_RO_DIR. Its path is
    # written there for run-app.sh and tear-down.sh to remove.
    @tmp_dir = Dir.mktmpdir('rpg-ro', '/tmp')
    @unix_socket = File.join(@tmp_dir, ".yb.127.0.0.1:#{port}")
    FileUtils.mkdir_p(@ro_dir)
    File.write(File.join(@ro_dir, 'tmp_dir'), @tmp_dir)
    pg_conf = postgresql_conf.lines.map(&:strip).reject(&:empty?).join(',')
    common = ["--tmp_dir=#{@tmp_dir}", '--stop_on_parent_termination', "--webserver_interface=#{RO_HOST}"]
    @pids = []
    # initialize raising leaves the spec no server to tear down.
    begin
      @pids << spawn_logged(File.join(yb, 'bin', 'yb-master'), 'master',
                            "--rpc_bind_addresses=#{RO_HOST}:7100", "--master_addresses=#{RO_HOST}:7100",
                            '--replication_factor=1', *common)
      @pids << spawn_logged(File.join(yb, 'bin', 'yb-tserver'), 'tserver',
                            "--rpc_bind_addresses=#{RO_HOST}:9100", "--tserver_master_addrs=#{RO_HOST}:7100",
                            '--start_pgsql_proxy', "--pgsql_proxy_bind_address=127.0.0.1:#{port}",
                            "--pgsql_proxy_webserver_port=#{13000 + port - 5433}",
                            "--cql_proxy_bind_address=#{RO_HOST}:9042", '--start_redis_proxy=false',
                            "--ysql_pg_conf_csv=#{pg_conf}", *common)
    rescue StandardError
      teardown
      raise
    end
    ysqlsh = File.join(yb, 'bin', 'ysqlsh')
    deadline = Time.now + 180
    until system(ysqlsh, '-h', '127.0.0.1', '-p', port.to_s, '-U', 'yugabyte', '-d', 'postgres',
                 '-c', 'select 1', out: File::NULL, err: File::NULL)
      if Time.now > deadline
        logs = %w[master tserver].map { |n| "#{n}:\n" + File.read(File.join(@ro_dir, "#{n}.out")).lines.last(20).join }
        teardown
        raise "read-only YugabyteDB on port #{port} did not accept connections in 180s\n#{logs.join("\n")}"
      end
      sleep 1
    end
  end

  def create_test_db; end

  def teardown
    (@pids || []).reverse_each do |pid|
      Process.kill('TERM', pid) rescue nil
      Process.wait(pid) rescue nil
    end
    @pids = []
    # The tserver's postgres processes, if any outlived it; the next spec
    # file starts this server on the same port again.
    system('pkill', '-KILL', '-f', @ro_dir) if @ro_dir
    FileUtils.rm_rf(@tmp_dir) if @tmp_dir
  end

  private

  def spawn_logged(bin, name, *flags)
    dir = File.join(@ro_dir, name)
    FileUtils.mkdir_p(dir)
    Process.spawn(bin, "--fs_data_dirs=#{dir}", *flags, out: File.join(@ro_dir, "#{name}.out"),
                  err: %i[child out])
  end
end

YSQL::TestingHelpers::PostgresServer.prepend(YbExternalServer)

class YbExampleLog
  RSpec::Core::Formatters.register self, :example_started, :example_passed, :example_failed,
                                    :example_pending

  def initialize(_output)
    @out = File.open(ENV.fetch('RSPEC_EXAMPLES_OUT'), 'a')
    @out.sync = true
    @current = ENV['RSPEC_CURRENT_EXAMPLE']
  end

  def example_started(n)
    File.write(@current, n.example.id) if @current
  end

  def example_passed(n)
    write(n.example, 'passed')
  end

  def example_pending(n)
    write(n.example, 'pending')
  end

  def example_failed(n)
    write(n.example, 'failed')
  end

  private

  def write(ex, status)
    err = ex.exception
    text = err ? ([err.class.name + ': ' + err.message.to_s] + Array(err.backtrace).first(15)).join("\n") : ''
    @out.puts JSON.generate(file_path: ex.metadata[:file_path], description: ex.full_description,
                            id: ex.id, location: ex.location, status: status, error: text[0, 6000])
  end
end

RSpec.configure { |c| c.add_formatter(YbExampleLog) }

if (skip_file = ENV['RSPEC_SKIP_IDS']) && File.file?(skip_file)
  YB_SKIP_IDS = File.readlines(skip_file, chomp: true).reject(&:empty?).to_set
  RSpec.configure do |c|
    # The spec file of the example's id (rerun_file_path), as test_ids name it.
    c.filter_run_excluding full_description: lambda { |desc, meta|
      YB_SKIP_IDS.include?("#{meta[:rerun_file_path].to_s.sub(%r{\A\./}, '')}::#{desc}")
    }
  end
end

# One example may not take the stage with it: with Connection Manager on,
# "accepts nil as the timeout in #wait_for_notify" waited for a notification
# that never arrived until the stage's limit (RPG-01).
require 'timeout'
EXAMPLE_TIMEOUT = Integer(ENV.fetch('RSPEC_EXAMPLE_TIMEOUT', '120'))
RSpec.configure do |c|
  c.around(:each) do |ex|
    Timeout.timeout(EXAMPLE_TIMEOUT, Timeout::Error,
                    "example took over #{EXAMPLE_TIMEOUT}s (RSPEC_EXAMPLE_TIMEOUT)") { ex.run }
  end
end
