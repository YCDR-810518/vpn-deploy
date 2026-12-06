"""Small protobuf client for the Xray 25.9.11 Handler and Stats APIs.

Field numbers and type names follow the upstream v25.9.11 .proto files.
The subset deliberately avoids depending on the full Xray build toolchain.
"""
import grpc
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory


def messages():
    pool = descriptor_pool.DescriptorPool()
    definitions = [
        ('xray.common.serial', {'TypedMessage': [('type',1,'string'),('value',2,'bytes')]}),
        ('xray.common.protocol', {'User': [('level',1,'uint32'),('email',2,'string'),('account',3,'xray.common.serial.TypedMessage')]}),
        ('xray.proxy.vless', {'Account': [('id',1,'string'),('flow',2,'string')]}),
        ('xray.app.proxyman.command', {
            'AddUserOperation':[('user',1,'xray.common.protocol.User')],
            'RemoveUserOperation':[('email',1,'string')],
            'AlterInboundRequest':[('tag',1,'string'),('operation',2,'xray.common.serial.TypedMessage')],
            'GetInboundUserRequest':[('tag',1,'string'),('email',2,'string')],
            'GetInboundUserResponse':[('users',1,'xray.common.protocol.User','repeated')],
        }),
        ('xray.app.stats.command', {
            'QueryStatsRequest':[('pattern',1,'string'),('reset',2,'bool')],
            'Stat':[('name',1,'string'),('value',2,'int64')],
            'QueryStatsResponse':[('stat',1,'xray.app.stats.command.Stat','repeated')],
        }),
    ]
    kinds = {'string':9,'bytes':12,'uint32':13,'int64':3,'bool':8}
    result = {}
    filenames = {}
    for package, types in definitions:
        file = descriptor_pb2.FileDescriptorProto(name=package+'.proto',package=package,syntax='proto3')
        for name, fields in types.items():
            message = file.message_type.add(name=name)
            for entry in fields:
                field = message.field.add(name=entry[0],number=entry[1],type=kinds.get(entry[2],11),
                                          label=3 if len(entry)>3 else 1)
                if entry[2] not in kinds:
                    field.type_name='.'+entry[2]
                    other=entry[2].rsplit('.',1)[0]
                    if other!=package and filenames[other] not in file.dependency:
                        file.dependency.append(filenames[other])
        pool.Add(file)
        filenames[package]=file.name
        for name in types:
            result[name]=message_factory.GetMessageClass(pool.FindMessageTypeByName(package+'.'+name))
    return result


M = messages()


class Xray:
    def __init__(self, address, tag):
        self.channel=grpc.insecure_channel(address)
        self.tag=tag

    def handler(self, method, request, response=None):
        rpc=self.channel.unary_unary('/xray.app.proxyman.command.HandlerService/'+method,
            request_serializer=lambda item:item.SerializeToString(),
            response_deserializer=response.FromString if response else lambda value:value)
        return rpc(request,timeout=5)

    def users(self):
        response=self.handler('GetInboundUsers',M['GetInboundUserRequest'](tag=self.tag),M['GetInboundUserResponse'])
        return {user.email for user in response.users}

    def add(self, identity, user_uuid, flow=''):
        account=M['Account'](id=user_uuid,flow=flow)
        user=M['User'](email=identity,level=0,account=M['TypedMessage'](type='xray.proxy.vless.Account',value=account.SerializeToString()))
        operation=M['AddUserOperation'](user=user)
        self.handler('AlterInbound',M['AlterInboundRequest'](tag=self.tag,
            operation=M['TypedMessage'](type='xray.app.proxyman.command.AddUserOperation',value=operation.SerializeToString())))

    def remove(self, identity):
        operation=M['RemoveUserOperation'](email=identity)
        self.handler('AlterInbound',M['AlterInboundRequest'](tag=self.tag,
            operation=M['TypedMessage'](type='xray.app.proxyman.command.RemoveUserOperation',value=operation.SerializeToString())))

    def stats(self):
        rpc=self.channel.unary_unary('/xray.app.stats.command.StatsService/QueryStats',
            request_serializer=lambda item:item.SerializeToString(),response_deserializer=M['QueryStatsResponse'].FromString)
        return {entry.name:entry.value for entry in rpc(M['QueryStatsRequest'](pattern='user>>>vpn_',reset=False),timeout=5).stat}
